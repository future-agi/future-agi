"""
Tests for the Custom Dashboards feature.

Covers:
- Dashboard CRUD API
- DashboardWidget CRUD API
- DashboardQueryBuilder (all metric types, time ranges, filters, breakdowns)
- Serializer validation
- Metrics discovery endpoint
- Query execution (mocked ClickHouse)
"""

import hashlib
import inspect
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from threading import Lock
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch
from urllib.parse import urlencode

import pytest
from clickhouse_connect.driver.binding import finalize_query
from clickhouse_driver.errors import NetworkError, ServerException
from django.conf import settings
from django.core import signing

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_dataset import Dataset
from tfc.utils.error_codes import get_error_message
from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.models.project import Project
from tracer.serializers.dashboard import (
    DashboardCreateUpdateSerializer,
    DashboardFilterValuesResponseSerializer,
    DashboardQueryApiResponseSerializer,
    DashboardQuerySerializer,
    DashboardQuerySeriesSerializer,
    DashboardWidgetSerializer,
)
from tracer.services.clickhouse.attribute_cursor_state import (
    ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS,
    AttributeCursorSeenState,
    load_attribute_cursor_seen_state,
    persist_attribute_cursor_seen_state,
)
from tracer.services.clickhouse.attribute_reads import (
    ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS,
    ATTRIBUTE_READ_METADATA_TIMEOUT_MS,
    AttributeReadMetadata,
    AttributeValueCursorPageRead,
    AttributeValueRead,
    AttributeValueRow,
    attribute_value_cursor_digest,
)
from tracer.services.clickhouse.filter_value_reads import (
    FILTER_VALUE_CURSOR_INITIAL_SEGMENT,
    _value_digest,
)
from tracer.services.clickhouse.list_cursor import (
    CURSOR_SALT,
    decode_list_cursor,
    encode_list_cursor,
)
from tracer.services.clickhouse.query_builders.dashboard import (
    AGGREGATIONS,
    FILTER_OPERATORS,
    GRANULARITY_TO_CH,
    PRESET_RANGES,
    SYSTEM_METRICS,
    DashboardQueryBuilder,
    InvalidMetricCombinationError,
    _coerce_filter_value,
    _generate_time_buckets,
    _prefix_spans_columns,
)
from tracer.services.clickhouse.query_builders.dashboard_base import (
    DashboardQueryBuilderBase,
)
from tracer.services.clickhouse.query_builders.dataset_dashboard import (
    DatasetQueryBuilder,
)
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.server_readonly import without_query_settings
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.exact_aggregation_cache import snapshot_cache_key
from tracer.utils.graphs_optimized import EvalGraphReadError
from tracer.views.dashboard import (
    _DASHBOARD_EXACT_QUERY_TIMEOUT_MS,
    _DASHBOARD_TRACE_READ_SETTINGS,
    DashboardExactReadError,
    DashboardReadQuerySerializer,
    DashboardViewSet,
    DashboardWidgetViewSet,
    _fetch_exact_dashboard_rows,
    _materialize_dashboard_query_scope,
    _normalize_dashboard_query_filters,
)


def _attribute_value_read(
    values=(), *, attribute_type="string", complete=True, error_code=None
):
    now = datetime(2026, 8, 1, tzinfo=UTC)
    return AttributeValueRead(
        tuple(AttributeValueRow(value, attribute_type, 1) for value in values),
        AttributeReadMetadata(
            query_complete=complete,
            query_status="complete" if complete else "degraded",
            query_error_code=error_code,
            query_window_start=now - timedelta(days=365),
            query_window_end=now,
            query_count=5,
        ),
    )


def _attribute_value_cursor_page(
    values,
    *,
    has_more,
    browse_status=None,
    next_before_identity=None,
    next_resume_identity=None,
    next_resume_member_offset=0,
    seen_value_digests=(),
    next_segment_start=None,
):
    now = datetime(2026, 8, 1, tzinfo=UTC)
    return AttributeValueCursorPageRead(
        tuple(AttributeValueRow(value, "string", 1) for value in values),
        AttributeReadMetadata(
            query_complete=True,
            query_status="complete",
            query_error_code=None,
            query_window_start=now - timedelta(days=365),
            query_window_end=now,
            query_count=2,
        ),
        has_more=has_more,
        next_segment_end=now,
        next_before_identity=next_before_identity,
        next_resume_identity=next_resume_identity,
        next_resume_member_offset=next_resume_member_offset,
        seen_value_digests=seen_value_digests,
        browse_status=browse_status or ("continuation" if has_more else "exhausted"),
        next_segment_start=next_segment_start,
    )


class _DashboardFullWindowAnalytics:
    def __init__(self, *, failure=None):
        self.failure = failure
        self.calls = []

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        copied_params = dict(params)
        self.calls.append((query, copied_params, timeout_ms, dict(settings)))
        if self.failure is not None:
            raise self.failure
        return SimpleNamespace(
            data=[{"time_bucket": params["start_date"], "value": 1}],
            columns=["time_bucket", "value"],
        )


class _ProductionShapedDashboardAnalytics:
    """Model the observed 114.4M-row exact dashboard scan."""

    rows_to_read = 114_400_000

    def __init__(self):
        self.calls = []

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, params, timeout_ms, settings))
        assert "max_rows_to_read" not in settings
        return SimpleNamespace(
            data=[
                {
                    "time_bucket": params["start_date"],
                    "value": 1,
                    "eval_attempts": 1,
                }
            ],
            columns=["time_bucket", "value", "eval_attempts"],
        )


class _UngroupedTraceMetricBuilder:
    """Controller fixture: each synthetic SQL string is its own metric group."""

    @staticmethod
    def group_prepared_metric_queries(prepared):
        return [((index,), None) for index in range(len(prepared))]


def _recording_dashboard_builder(configs):
    class RecordingDashboardBuilder(_UngroupedTraceMetricBuilder):
        def __init__(self, config):
            self.config = config
            self.metrics = config["metrics"]
            configs.append(config)

        def parse_time_range(self):
            time_range = self.config["time_range"]
            if time_range.get("custom_start") and time_range.get("custom_end"):
                start = time_range["custom_start"]
                end = time_range["custom_end"]
                return (
                    start
                    if isinstance(start, datetime)
                    else datetime.fromisoformat(start),
                    end if isinstance(end, datetime) else datetime.fromisoformat(end),
                )
            return (
                datetime(2026, 7, 1, tzinfo=UTC),
                datetime(2026, 8, 1, tzinfo=UTC),
            )

        def build_metric_query(self, metric):
            window = self.config["time_range"]
            start = window["custom_start"]
            end = window["custom_end"]
            return (
                f"SELECT exact {metric['id']} metric",
                {
                    "start_date": (
                        start
                        if isinstance(start, datetime)
                        else datetime.fromisoformat(start)
                    ),
                    "end_date": (
                        end
                        if isinstance(end, datetime)
                        else datetime.fromisoformat(end)
                    ),
                },
            )

        @staticmethod
        def metric_info(metric):
            return dict(metric)

        def format_results(self, metric_results, **_kwargs):
            return {
                "metrics": [metric_info for metric_info, _rows in metric_results],
                "time_range": self.config["time_range"],
                "granularity": self.config["granularity"],
            }

    return RecordingDashboardBuilder


def _dashboard_full_window_params(*, days):
    return {
        "start_date": datetime(2026, 8, 1, 0, 0),
        "end_date": datetime(2026, 8, 1, 0, 0) + timedelta(days=days),
        "filter_identity": ("final_status", "Rechazado", 0.8, True),
    }


@pytest.mark.unit
def test_dashboard_exact_rows_use_one_full_window_statement_unchanged():
    analytics = _DashboardFullWindowAnalytics()
    settings = dict(_DASHBOARD_TRACE_READ_SETTINGS)
    params = _dashboard_full_window_params(days=365)

    rows = _fetch_exact_dashboard_rows(
        analytics=analytics,
        sql="SELECT exact dashboard metric",
        params=params,
        timeout_ms=_DASHBOARD_EXACT_QUERY_TIMEOUT_MS,
        settings=settings,
    )

    assert rows == [{"time_bucket": params["start_date"], "value": 1}]
    assert len(analytics.calls) == 1
    query, observed_params, timeout_ms, observed_settings = analytics.calls[0]
    assert query == "SELECT exact dashboard metric"
    assert observed_params == params
    assert timeout_ms == _DASHBOARD_EXACT_QUERY_TIMEOUT_MS
    assert observed_settings == settings
    assert "additional_table_filters" not in observed_settings
    assert "snapshot_version_ceiling" not in observed_params


@pytest.mark.unit
def test_dashboard_30d_114m_row_read_has_no_application_row_ceiling():
    analytics = _ProductionShapedDashboardAnalytics()
    params = _dashboard_full_window_params(days=30)
    sql = (
        "WITH window_global_latest_evals AS ("
        "SELECT * FROM usage_apicalllog "
        "WHERE created_at >= %(start_date)s AND created_at < %(end_date)s"
        ") SELECT time_bucket, avg(score) FROM window_global_latest_evals"
    )

    rows = _fetch_exact_dashboard_rows(
        analytics=analytics,
        sql=sql,
        params=params,
        timeout_ms=_DASHBOARD_EXACT_QUERY_TIMEOUT_MS,
        settings=_DASHBOARD_TRACE_READ_SETTINGS,
    )

    assert rows == [
        {
            "time_bucket": params["start_date"],
            "value": 1,
            "eval_attempts": 1,
        }
    ]
    assert len(analytics.calls) == 1
    observed_sql, observed_params, observed_timeout, observed_settings = (
        analytics.calls[0]
    )
    # Identity assertions make query/parameter cloning-and-rewriting fail this
    # test even when a rewritten mapping happens to compare equal.
    assert observed_sql is sql
    assert observed_params is params
    assert observed_settings is _DASHBOARD_TRACE_READ_SETTINGS
    assert observed_timeout == _DASHBOARD_EXACT_QUERY_TIMEOUT_MS
    assert "max_rows_to_read" not in observed_settings
    assert params == _dashboard_full_window_params(days=30)


@pytest.mark.unit
def test_dashboard_full_window_budget_failure_is_not_retried_or_partitioned():
    analytics = _DashboardFullWindowAnalytics(
        failure=ServerException("private read budget detail", code=159)
    )
    published = []
    params = _dashboard_full_window_params(days=30)

    with pytest.raises(ServerException):
        rows = _fetch_exact_dashboard_rows(
            analytics=analytics,
            sql="SELECT exact dashboard metric",
            params=params,
            timeout_ms=_DASHBOARD_EXACT_QUERY_TIMEOUT_MS,
            settings=_DASHBOARD_TRACE_READ_SETTINGS,
        )
        published.extend(rows)

    assert published == []
    assert len(analytics.calls) == 1
    assert analytics.calls[0][1] == params
    assert analytics.calls[0][2] == _DASHBOARD_EXACT_QUERY_TIMEOUT_MS


@pytest.mark.unit
def test_dashboard_full_window_read_keeps_all_independent_finite_limits():
    read_settings = _DASHBOARD_TRACE_READ_SETTINGS

    assert read_settings == {
        "max_threads": settings.DASHBOARD_TRACE_READ_MAX_THREADS,
        "max_bytes_to_read": settings.DASHBOARD_TRACE_READ_MAX_BYTES,
        "max_memory_usage": settings.DASHBOARD_TRACE_READ_MAX_MEMORY_BYTES,
        "read_overflow_mode": "throw",
        "max_result_rows": settings.DASHBOARD_TRACE_READ_MAX_RESULT_ROWS,
        "max_result_bytes": settings.DASHBOARD_TRACE_READ_MAX_RESULT_BYTES,
        "result_overflow_mode": "throw",
        "timeout_overflow_mode": "throw",
    }


@pytest.mark.unit
def test_dashboard_worker_has_one_deadline_for_every_exact_source():
    source = inspect.getsource(DashboardWidgetViewSet._execute_ch_query_config_inner)

    assert (
        _DASHBOARD_EXACT_QUERY_TIMEOUT_MS
        == settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
    )
    assert settings.GRAPH_BACKGROUND_WALL_MS > _DASHBOARD_EXACT_QUERY_TIMEOUT_MS
    assert source.count("ReadDeadline.start(") == 1
    assert source.count("timeout_ms=read_deadline.remaining_ms(") == 3
    assert (
        source.count("timeout_ms=read_deadline.remaining_ms(statement_timeout_ms)") == 3
    )
    assert source.count("read_deadline.remaining_ms(floor_ms=1)") == 1
    assert "query_timeout =" not in source


@pytest.mark.unit
def test_dashboard_worker_runs_each_metric_once_without_snapshot_ceiling_metadata():
    start = datetime(2025, 8, 1, tzinfo=UTC)
    end = datetime(2026, 8, 1, tzinfo=UTC)
    project_id = "00000000-0000-0000-0000-000000000010"
    eval_id = "00000000-0000-0000-0000-000000000040"
    workspace = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000020",
        organization_id="00000000-0000-0000-0000-000000000030",
    )
    query_config = {
        "project_ids": [project_id],
        "granularity": "day",
        "time_range": {
            "custom_start": start.isoformat(),
            "custom_end": end.isoformat(),
        },
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
                "source": "traces",
            },
            {
                "id": "traffic",
                "name": "traffic",
                "type": "system_metric",
                "aggregation": "count",
                "source": "traces",
            },
            {
                "id": eval_id,
                "name": "quality",
                "type": "eval_metric",
                "aggregation": "avg",
                "output_type": "SCORE",
                "source": "all",
            },
            {
                "id": "cost_breakdown.stt",
                "name": "cost_breakdown.stt",
                "type": "custom_attribute",
                "aggregation": "avg",
                "attribute_key": "cost_breakdown.stt",
                "attribute_type": "number",
                # Simulation custom attributes are stored on trace spans and
                # must enter the exact trace compiler, not the simulation one.
                "source": "simulation",
            },
        ],
        "filters": [],
        "breakdowns": [],
    }

    builder_configs = []

    class FakeTraceBuilder(_UngroupedTraceMetricBuilder):
        def __init__(self, config):
            self.config = config
            self.metrics = config["metrics"]
            builder_configs.append(config)

        def build_metric_query(self, metric):
            window = self.config["time_range"]
            return (
                f"SELECT {metric['id']} FROM spans",
                {
                    "start_date": datetime.fromisoformat(window["custom_start"]),
                    "end_date": datetime.fromisoformat(window["custom_end"]),
                },
            )

        @staticmethod
        def build_compatible_metric_group_query(*, latest_state):
            assert latest_state is True
            return None

        @staticmethod
        def metric_info(metric):
            return dict(metric)

        def format_results(self, metric_results, **_kwargs):
            return {
                "metrics": [metric_info for metric_info, _rows in metric_results],
                "time_range": self.config["time_range"],
                "granularity": self.config["granularity"],
            }

    analytics = _DashboardFullWindowAnalytics()
    deadline_lock = Lock()

    class TrackingDeadline:
        def __init__(self):
            self.next_timeout_ms = settings.GRAPH_BACKGROUND_WALL_MS
            self.statement_timeouts = []
            self.publication_fences = 0

        def remaining_ms(self, cap_ms=None, *, floor_ms=25):
            with deadline_lock:
                if cap_ms is None:
                    assert floor_ms == 1
                    self.publication_fences += 1
                    return 1_000
                timeout_ms = min(cap_ms, self.next_timeout_ms)
                self.next_timeout_ms -= 1_000
                self.statement_timeouts.append(timeout_ms)
                return timeout_ms

    deadline = TrackingDeadline()
    project_queryset = MagicMock()
    project_queryset.filter.return_value = project_queryset
    project_queryset.count.return_value = 1
    project_queryset.values_list.return_value = []

    with (
        patch(
            "tracer.views.dashboard._materialize_dashboard_query_scope",
            side_effect=lambda config, *_args, **_kwargs: config,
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
            "tracer.views.dashboard.DashboardQueryBuilderV2",
            FakeTraceBuilder,
        ),
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            return_value=analytics,
        ) as analytics_cls,
        patch(
            "tracer.views.dashboard.ReadDeadline.start",
            return_value=deadline,
        ) as deadline_start,
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            _exact_worker=True,
            cache_identity_override={
                "workspace_id": workspace.id,
                "query_config": query_config,
            },
        )

    assert len(analytics.calls) == 4
    analytics_cls.assert_called_once_with(
        read_timeout_ceiling_ms=settings.GRAPH_BACKGROUND_WALL_MS
    )
    deadline_start.assert_called_once_with(settings.GRAPH_BACKGROUND_WALL_MS)
    expected_timeouts = [
        settings.GRAPH_BACKGROUND_WALL_MS - (index * 1_000) for index in range(4)
    ]
    assert sorted(deadline.statement_timeouts, reverse=True) == expected_timeouts
    assert deadline.publication_fences == 1
    assert (
        sorted([call[2] for call in analytics.calls], reverse=True) == expected_timeouts
    )
    assert {call[0] for call in analytics.calls} == {
        "SELECT latency FROM spans",
        "SELECT traffic FROM spans",
        f"SELECT {eval_id} FROM spans",
        "SELECT cost_breakdown.stt FROM spans",
    }
    assert all(
        call_params["start_date"] == start
        and call_params["end_date"] == end
        and "snapshot_version_ceiling" not in call_params
        and "additional_table_filters" not in call_settings
        for _query, call_params, _timeout, call_settings in analytics.calls
    )
    assert builder_configs
    worker_config = builder_configs[0]
    assert worker_config["workspace_id"] == workspace.id
    assert worker_config["organization_id"] == workspace.organization_id
    assert {metric["source"] for metric in worker_config["metrics"]} <= {
        "traces",
        "all",
    }
    routed_custom_metric = next(
        metric
        for metric in worker_config["metrics"]
        if metric["id"] == "cost_breakdown.stt"
    )
    assert routed_custom_metric["source"] == "traces"
    result = response.data["result"]
    assert result["query_complete"] is True
    assert result["query_sampled"] is False
    assert "query_snapshot_version_ceiling" not in result
    assert "query_snapshot_capture_count" not in result
    assert "query_snapshot_relation_count" not in result


@pytest.mark.unit
def test_dashboard_cold_fallback_executes_directly_after_cache_probe():
    project_id = "00000000-0000-0000-0000-000000000010"
    workspace = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000020",
        organization_id="00000000-0000-0000-0000-000000000030",
    )
    query_config = {
        "project_ids": [project_id],
        "granularity": "day",
        "time_range": {
            "custom_start": datetime(2026, 7, 1, tzinfo=UTC).isoformat(),
            "custom_end": datetime(2026, 8, 1, tzinfo=UTC).isoformat(),
        },
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
                "source": "traces",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }
    builder_configs = []
    analytics = _DashboardFullWindowAnalytics()
    project_queryset = MagicMock()
    project_queryset.filter.return_value = project_queryset
    project_queryset.count.return_value = 1
    project_queryset.values_list.return_value = []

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
        ) as rollup,
        patch(
            "tracer.views.dashboard._project_queryset_for_dashboard_scope",
            return_value=project_queryset,
        ),
        patch(
            "tracer.views.dashboard.Project.objects.filter",
            return_value=project_queryset,
        ),
        patch(
            "tracer.views.dashboard.DashboardQueryBuilderV2",
            _recording_dashboard_builder(builder_configs),
        ),
        patch(
            "tracer.views.dashboard.DatasetQueryBuilder",
            _recording_dashboard_builder(builder_configs),
        ),
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            return_value=analytics,
        ),
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            side_effect=lambda _namespace, _identity, **kwargs: {
                **kwargs["pending_payload"],
                "query_refreshing": False,
                "query_refresh_failed": False,
            },
        ) as scheduler,
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            refresh=False,
        )

    assert response.status_code == 200
    assert len(analytics.calls) == 1
    assert builder_configs
    assert response.data["result"]["query_complete"] is True
    assert response.data["result"]["query_provenance"] == "exact_snapshot"
    assert response.data["result"]["query_exact"] is True
    rollup.assert_not_called()
    scheduler.assert_called_once()
    assert scheduler.call_args.kwargs["schedule_on_miss"] is False


@pytest.mark.unit
def test_dashboard_worker_preserves_complete_payload_when_formatting_crosses_deadline():
    start = datetime(2026, 7, 1, tzinfo=UTC)
    end = datetime(2026, 8, 1, tzinfo=UTC)
    project_id = "00000000-0000-0000-0000-000000000010"
    workspace = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000020",
        organization_id="00000000-0000-0000-0000-000000000030",
    )
    query_config = {
        "project_ids": [project_id],
        "granularity": "day",
        "time_range": {
            "custom_start": start.isoformat(),
            "custom_end": end.isoformat(),
        },
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
                "source": "traces",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }
    builder_configs = []
    BaseBuilder = _recording_dashboard_builder(builder_configs)
    formatting = {"complete": False}

    class FormattingBuilder(BaseBuilder):
        def format_results(self, metric_results, **kwargs):
            formatted = super().format_results(metric_results, **kwargs)
            formatting["complete"] = True
            return formatted

    class ExpiresAfterFormattingDeadline:
        def __init__(self):
            self.fences = 0

        def remaining_ms(self, cap_ms=None, *, floor_ms=25):
            if cap_ms is not None:
                return min(cap_ms, _DASHBOARD_EXACT_QUERY_TIMEOUT_MS)
            assert floor_ms == 1
            self.fences += 1
            if self.fences == 1:
                return 1
            raise ReadDeadlineExceeded("deadline")

    analytics = _DashboardFullWindowAnalytics()
    project_queryset = MagicMock()
    project_queryset.filter.return_value = project_queryset
    project_queryset.count.return_value = 1
    project_queryset.values_list.return_value = []

    with (
        patch(
            "tracer.views.dashboard._materialize_dashboard_query_scope",
            side_effect=lambda config, *_args, **_kwargs: config,
        ),
        patch(
            "tracer.views.dashboard._project_queryset_for_dashboard_scope",
            return_value=project_queryset,
        ),
        patch(
            "tracer.views.dashboard.Project.objects.filter",
            return_value=project_queryset,
        ),
        patch("tracer.views.dashboard.DashboardQueryBuilderV2", FormattingBuilder),
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            return_value=analytics,
        ),
        patch(
            "tracer.views.dashboard.ReadDeadline.start",
            return_value=ExpiresAfterFormattingDeadline(),
        ),
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            _exact_worker=True,
            cache_identity_override={
                "workspace_id": workspace.id,
                "query_config": query_config,
            },
        )

    assert formatting["complete"] is True
    assert len(analytics.calls) == 1
    assert response.status_code == 200
    assert response.data["result"]["query_complete"] is True
    assert response.data["result"]["query_sampled"] is False


@pytest.mark.unit
def test_dashboard_foreground_formatting_deadline_does_not_repeat_complete_read():
    start = datetime(2026, 7, 1, tzinfo=UTC)
    end = datetime(2026, 8, 1, tzinfo=UTC)
    project_id = "00000000-0000-0000-0000-000000000010"
    workspace = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000020",
        organization_id="00000000-0000-0000-0000-000000000030",
    )
    query_config = {
        "project_ids": [project_id],
        "granularity": "day",
        "time_range": {
            "custom_start": start.isoformat(),
            "custom_end": end.isoformat(),
        },
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
                "source": "traces",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }
    builder_configs = []
    BaseBuilder = _recording_dashboard_builder(builder_configs)
    formatting = {"complete": False}

    class FormattingBuilder(BaseBuilder):
        def format_results(self, metric_results, **kwargs):
            formatted = super().format_results(metric_results, **kwargs)
            formatting["complete"] = True
            return formatted

    class ExpiresAfterFormattingDeadline:
        def __init__(self):
            self.fences = 0

        def remaining_ms(self, cap_ms=None, *, floor_ms=25):
            if cap_ms is not None:
                return min(cap_ms, _DASHBOARD_EXACT_QUERY_TIMEOUT_MS)
            assert floor_ms == 1
            self.fences += 1
            if self.fences == 1:
                return 1
            raise ReadDeadlineExceeded("deadline")

    analytics = _DashboardFullWindowAnalytics()
    project_queryset = MagicMock()
    project_queryset.filter.return_value = project_queryset
    project_queryset.count.return_value = 1
    project_queryset.values_list.return_value = []
    pending = {
        "metrics": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
        "query_refreshing": True,
    }

    with (
        patch(
            "tracer.views.dashboard._materialize_dashboard_query_scope",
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
        patch("tracer.views.dashboard.DashboardQueryBuilderV2", FormattingBuilder),
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            return_value=analytics,
        ),
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            return_value={
                **pending,
                "query_refreshing": False,
            },
        ),
        patch(
            "tracer.views.dashboard._read_public_dashboard_query",
            return_value=pending,
        ) as schedule,
        patch(
            "tracer.views.dashboard.ReadDeadline.start",
            return_value=ExpiresAfterFormattingDeadline(),
        ),
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
        )

    assert formatting["complete"] is True
    assert len(analytics.calls) == 1
    assert response.status_code == 200
    assert response.data["result"]["query_status"] == "complete"
    assert response.data["result"]["query_complete"] is True
    assert response.data["result"]["query_sampled"] is False
    schedule.assert_not_called()


@pytest.mark.django_db
def test_dashboard_worker_accepts_legacy_null_project_in_default_workspace_scope(
    organization,
    workspace,
):
    workspace_project = Project.no_workspace_objects.create(
        name="Workspace project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    legacy_project = Project.no_workspace_objects.create(
        name="Legacy null project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    Project.no_workspace_objects.filter(id=legacy_project.id).update(workspace=None)
    legacy_project.refresh_from_db()
    assert legacy_project.workspace_id is None
    query_config = {
        "project_ids": [str(workspace_project.id), str(legacy_project.id)],
        "granularity": "day",
        "time_range": {"preset": "30D"},
        "metrics": [
            {
                "id": "project",
                "name": "project",
                "type": "system_metric",
                "source": "traces",
                "aggregation": "avg",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }
    builder_configs = []

    class FakeTraceBuilder(_UngroupedTraceMetricBuilder):
        def __init__(self, config):
            self.config = config
            self.metrics = config["metrics"]
            builder_configs.append(config)

        def build_metric_query(self, metric):
            window = self.config["time_range"]
            return (
                "SELECT exact project metric FROM spans FINAL",
                {
                    "start_date": datetime.fromisoformat(window["custom_start"]),
                    "end_date": datetime.fromisoformat(window["custom_end"]),
                },
            )

        @staticmethod
        def metric_info(metric):
            return dict(metric)

        def format_results(self, metric_results, **_kwargs):
            return {
                "metrics": [metric_info for metric_info, _rows in metric_results],
                "time_range": self.config["time_range"],
                "granularity": self.config["granularity"],
            }

    analytics = _DashboardFullWindowAnalytics()
    with (
        patch(
            "tracer.views.dashboard.DashboardQueryBuilderV2",
            FakeTraceBuilder,
        ),
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            return_value=analytics,
        ),
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            _exact_worker=True,
            cache_identity_override={
                "workspace_id": str(workspace.id),
                "query_config": query_config,
            },
        )

    assert response.status_code == 200
    assert len(analytics.calls) == 1
    assert builder_configs
    assert set(builder_configs[0]["project_ids"]) == {
        str(workspace_project.id),
        str(legacy_project.id),
    }
    assert response.data["result"]["query_complete"] is True


@pytest.mark.django_db
@pytest.mark.parametrize("source", ["traces", "simulation"])
def test_trace_query_reads_labels_only_for_trace_annotation_filter(
    workspace, observe_project, sample_query_config, source
):
    project_id = str(observe_project.id)
    label_id = uuid.uuid4()
    sample_query_config["project_ids"] = [project_id]
    sample_query_config["time_range"] = {
        "custom_start": "2025-01-01T00:00:00.123456Z",
        "custom_end": "2025-01-02T00:00:00Z",
    }
    view = DashboardWidgetViewSet()
    with (
        patch("tracer.views.dashboard._run_filter_value_pg_read") as labels,
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            return_value=None,
        ),
        patch("tracer.views.dashboard.V2AnalyticsQueryService"),
        patch("tracer.views.dashboard.probe_candidate_estimates", return_value={}),
        patch(
            "tracer.views.dashboard._fetch_exact_dashboard_rows",
            return_value=[],
        ) as read,
    ):
        labels.side_effect = AssertionError("This query needs no annotation labels")
        baseline = view._execute_ch_query_config(sample_query_config, workspace)
        assert baseline.status_code == 200
        assert baseline.data["result"]["query_complete"] is True
        if source == "traces":
            labels.side_effect = None
            labels.return_value = {project_id: [SimpleNamespace(id=label_id)]}
        sample_query_config["metrics"][0]["filters"] = [
            {
                "column_id": "has_annotation",
                "source": source,
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": True,
                },
            }
        ]
        response = view._execute_ch_query_config(sample_query_config, workspace)

    assert response.status_code == 200
    assert response.data["result"]["query_complete"] is True
    unfiltered, filtered = read.call_args_list
    assert unfiltered.kwargs["params"]["start_date"].microsecond == 123456
    assert "annotation_presence" not in unfiltered.kwargs["sql"]
    sql = filtered.kwargs["sql"]
    params = filtered.kwargs["params"]
    if source == "traces":
        labels.assert_called_once()
        assert "annotation_presence.label_id IN %(annotation_presence_labels_0)s" in sql
        assert params["annotation_presence_labels_0"] == (str(label_id),)
    else:
        labels.assert_not_called()
        assert sql == unfiltered.kwargs["sql"]
        assert params == unfiltered.kwargs["params"]


@pytest.mark.django_db
@pytest.mark.parametrize("per_metric", [False, True], ids=["global", "metric"])
def test_trace_refresh_freezes_labels_for_null_annotation_presence(
    workspace, observe_project, sample_query_config, per_metric
):
    from tracer.services.exact_aggregation_cache import normalized_snapshot_identity
    from tracer.tasks.exact_aggregation import _load_exact_payload

    project_id = str(observe_project.id)
    label_id = uuid.uuid4()
    sample_query_config["project_ids"] = [project_id]
    selection = sample_query_config["metrics"][0] if per_metric else sample_query_config
    selection["filters"] = [
        {
            "column_id": "has_annotation",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "boolean",
                "filter_op": "is_null",
            },
        }
    ]
    with (
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            side_effect=[None, {"query_refreshing": True}],
        ) as schedule,
        patch(
            "tracer.views.dashboard._run_filter_value_pg_read",
            return_value={project_id: [SimpleNamespace(id=label_id)]},
        ) as labels,
        patch("tracer.views.dashboard.V2AnalyticsQueryService"),
        patch("tracer.views.dashboard.probe_candidate_estimates", return_value={}),
        patch(
            "tracer.views.dashboard._fetch_exact_dashboard_rows", return_value=[]
        ) as read,
    ):
        refresh = DashboardWidgetViewSet()._execute_ch_query_config(
            sample_query_config, workspace, refresh=True
        )
        assert refresh.status_code == 200
        probe, dispatch = schedule.call_args_list
        assert probe.args == dispatch.args
        assert dispatch.kwargs["refresh"] is True
        namespace, identity = dispatch.args
        assert namespace == "dashboard-query"
        identity = normalized_snapshot_identity(identity)
        assert identity["query_config"]["annotation_label_ids_by_project"] == {
            project_id: [str(label_id)]
        }
        assert _load_exact_payload(namespace, identity)["query_complete"] is True

    labels.assert_called_once()
    read.assert_called_once()
    assert "0 = 1" in read.call_args.kwargs["sql"]


@pytest.mark.django_db
@pytest.mark.parametrize("per_metric", [False, True], ids=["global", "metric"])
def test_trace_refresh_with_simulation_annotation_filter_waits_for_ready_workers(
    workspace, observe_project, sample_query_config, settings, per_metric
):
    from tracer.services.exact_aggregation_cache import read_or_schedule_exact_snapshot
    from tracer.tasks.exact_aggregation import refresh_exact_aggregation_snapshot

    settings.EXACT_AGGREGATION_TASK_QUEUE = "exact_aggregation"
    settings.DASHBOARD_V1_REFRESH_WORKERS_READY = False
    sample_query_config["project_ids"] = [str(observe_project.id)]
    sample_query_config["time_range"] = {
        "custom_start": "2025-01-01T00:00:00Z",
        "custom_end": "2025-01-02T00:00:00Z",
    }
    selection = sample_query_config["metrics"][0] if per_metric else sample_query_config
    selection["filters"] = [
        {
            "column_id": "has_annotation",
            "source": "simulation",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "boolean",
                "filter_op": "equals",
                "filter_value": True,
            },
        }
    ]
    view = DashboardWidgetViewSet()
    with (
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            wraps=read_or_schedule_exact_snapshot,
        ),
        patch.object(refresh_exact_aggregation_snapshot, "apply_async") as enqueue,
        patch("tracer.views.dashboard.V2AnalyticsQueryService"),
        patch("tracer.views.dashboard.probe_candidate_estimates", return_value={}),
        patch("tracer.views.dashboard._fetch_exact_dashboard_rows", return_value=[]),
    ):
        inline = view._execute_ch_query_config(
            sample_query_config, workspace, refresh=True
        )
        assert inline.status_code == 200
        assert inline.data["result"]["query_complete"] is True
        # No worker is dispatched while the versioned workers are not ready.
        enqueue.assert_not_called()

        settings.DASHBOARD_V1_REFRESH_WORKERS_READY = True
        refresh = view._execute_ch_query_config(
            sample_query_config, workspace, refresh=True
        )
        assert refresh.status_code == 200
        enqueue.assert_called_once()
        job = enqueue.call_args.kwargs["kwargs"]
        assert job["namespace"] == "dashboard-query-source-scoped-v1"


@pytest.mark.django_db
def test_dashboard_refresh_preserves_ordered_attribute_selections(
    workspace, observe_project
):
    from tracer.tasks.exact_aggregation import _load_exact_payload

    attribute = {
        "name": "duration_ms",
        "attribute_key": "duration_ms",
        "type": "custom_attribute",
        "aggregation": "avg",
    }
    simulation = {**attribute, "source": "simulation"}
    traces = {**attribute, "source": "traces"}
    config = {
        "project_ids": [str(observe_project.id)],
        "time_range": {
            "custom_start": "2025-01-01T00:00:00Z",
            "custom_end": "2025-01-02T00:00:00Z",
        },
        "metrics": [simulation, {**traces, "aggregation": "max"}, traces, simulation],
    }
    with (
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot", return_value=None
        ) as probe,
        patch("tracer.views.dashboard.V2AnalyticsQueryService"),
        patch("tracer.views.dashboard.probe_candidate_estimates", return_value={}),
        patch("tracer.views.dashboard._fetch_exact_dashboard_rows", return_value=[]),
    ):
        inline = DashboardWidgetViewSet()._execute_ch_query_config(config, workspace)
        assert inline.status_code == 200
        namespace, identity = probe.call_args.args
        selections = identity["query_config"]["metrics"]
        assert [m["source"] for m in selections] == ["simulation", "traces", "traces"]
        replay = _load_exact_payload(namespace, identity)

    inline_metrics = inline.data["result"]["metrics"]
    assert [m["aggregation"] for m in inline_metrics] == ["avg", "max", "avg"]
    assert replay["metrics"] == inline_metrics


@pytest.mark.django_db
def test_dashboard_refresh_preserves_skill_filter_groups(
    workspace, observe_project, sample_query_config, settings
):
    from tracer.services.exact_aggregation_cache import normalized_snapshot_identity
    from tracer.tasks.exact_aggregation import _load_exact_payload
    from tracer.tests.test_skill_filters import SKILL, skill

    settings.DASHBOARD_V1_REFRESH_WORKERS_READY = True
    skill_id = skill("id", SKILL)
    agent = skill("agent", "support")
    metric = sample_query_config["metrics"][0]
    together = {**metric, "filters": [skill_id, agent]}
    separate = {**metric, "filters": [skill_id, {**agent, "group": 1}]}
    config = {
        **sample_query_config,
        "project_ids": [str(observe_project.id)],
        "time_range": {
            "custom_start": "2025-01-01T00:00:00Z",
            "custom_end": "2025-01-02T00:00:00Z",
        },
        "metrics": [separate, together, separate],
    }

    def rows_for_groups(*, sql, params, **_kwargs):
        assert SKILL in params.values() and "support" in params.values()
        assert "skill_id = " in sql and "agent_name = " in sql
        groups = sql.count("skill_load_keys AS (")
        return [{"time_bucket": params["start_date"], "value": groups}]

    view = DashboardWidgetViewSet()
    with (
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            side_effect=[None, None, {"query_refreshing": True}],
        ) as schedule,
        patch("tracer.views.dashboard.V2AnalyticsQueryService"),
        patch("tracer.views.dashboard.probe_candidate_estimates", return_value={}),
        patch("tracer.views.dashboard._fetch_exact_dashboard_rows", rows_for_groups),
    ):
        inline = view._execute_ch_query_config(config, workspace)
        refresh = view._execute_ch_query_config(config, workspace, refresh=True)
        assert inline.status_code == refresh.status_code == 200
        inline_probe, refresh_probe, dispatch = schedule.call_args_list
        assert inline_probe.args == refresh_probe.args == dispatch.args
        namespace, identity = dispatch.args
        assert dispatch.kwargs["refresh"] is True
        assert namespace == "dashboard-query-filter-groups-v1"
        replay = _load_exact_payload(namespace, normalized_snapshot_identity(identity))

    for result in (inline.data["result"], replay):
        assert [
            item["series"][0]["data"][0]["value"] for item in result["metrics"]
        ] == [2, 1]


@pytest.mark.django_db
@pytest.mark.parametrize("with_dataset", [True, False], ids=["populated", "empty"])
def test_mixed_metric_refresh_preserves_first_selection_order(
    workspace, user, observe_project, with_dataset, settings
):
    from tracer.services.exact_aggregation_cache import read_or_schedule_exact_snapshot
    from tracer.tasks.exact_aggregation import (
        _load_exact_payload,
        refresh_exact_aggregation_snapshot,
    )

    settings.EXACT_AGGREGATION_TASK_QUEUE = "exact_aggregation"
    settings.DASHBOARD_V1_REFRESH_WORKERS_READY = False
    row_count = {
        "id": "row_count",
        "name": "row_count",
        "type": "system_metric",
        "source": "datasets",
        "aggregation": "count",
    }
    latency = {
        "id": "latency",
        "name": "latency",
        "type": "system_metric",
        "source": "traces",
        "aggregation": "avg",
    }
    if with_dataset:
        Dataset.no_workspace_objects.create(
            name="Daily counts",
            organization=workspace.organization,
            workspace=workspace,
            user=user,
        )
        metrics = [row_count, latency, row_count]
        expected_ids = ["row_count", "latency"]
    else:
        metrics = [latency, row_count, latency]
        expected_ids = ["latency", "row_count"]
    config = {
        "project_ids": [str(observe_project.id)],
        "time_range": {"preset": "7D"},
        "metrics": metrics,
    }
    view = DashboardWidgetViewSet()
    with (
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            wraps=read_or_schedule_exact_snapshot,
        ) as schedule,
        patch.object(refresh_exact_aggregation_snapshot, "apply_async") as enqueue,
        patch("tracer.views.dashboard.V2AnalyticsQueryService"),
        patch("tracer.views.dashboard.AnalyticsQueryService"),
        patch("tracer.views.dashboard.get_clickhouse_client"),
        patch("tracer.views.dashboard.probe_candidate_estimates", return_value={}),
        patch(
            "tracer.views.dashboard._fetch_exact_dashboard_rows", return_value=[]
        ) as read,
    ):
        inline = view._execute_ch_query_config(config, workspace, refresh=True)
        assert inline.status_code == 200
        assert inline.data["result"]["query_complete"] is True
        enqueue.assert_not_called()

        settings.DASHBOARD_V1_REFRESH_WORKERS_READY = True
        refresh = view._execute_ch_query_config(config, workspace, refresh=True)
        assert refresh.status_code == 200
        inline_probe, refresh_probe, dispatch = schedule.call_args_list
        assert inline_probe.args == refresh_probe.args == dispatch.args
        assert dispatch.kwargs["refresh"] is True
        enqueue.assert_called_once()
        assert enqueue.call_args.kwargs["queue"] == "exact_aggregation"
        job = enqueue.call_args.kwargs["kwargs"]
        namespace, identity = job["namespace"], job["identity"]
        assert namespace == "dashboard-query-selection-order-v1"
        assert snapshot_cache_key(namespace, identity) == snapshot_cache_key(
            *dispatch.args
        )
        assert snapshot_cache_key(namespace, identity) not in {
            snapshot_cache_key("dashboard-query", identity),
            snapshot_cache_key("dashboard-query-source-scoped-v1", identity),
        }
        replay = _load_exact_payload(namespace, identity)

    assert [m["id"] for m in inline.data["result"]["metrics"]] == expected_ids
    assert [m["id"] for m in replay["metrics"]] == expected_ids
    assert read.call_count == (4 if with_dataset else 2)


@pytest.mark.django_db
def test_dashboard_worker_requires_a_result_for_each_selection(
    workspace, observe_project, sample_query_config
):
    sample_query_config["project_ids"] = [str(observe_project.id)]
    metric = sample_query_config["metrics"][0]
    sample_query_config["metrics"] = [metric, {**metric, "aggregation": "max"}]
    with (
        patch.object(
            DashboardQueryBuilderV2,
            "group_prepared_metric_queries",
            return_value=[((0,), None)],
        ),
        patch("tracer.views.dashboard.V2AnalyticsQueryService"),
        patch("tracer.views.dashboard.probe_candidate_estimates", return_value={}),
        patch("tracer.views.dashboard._fetch_exact_dashboard_rows", return_value=[]),
        pytest.raises(DashboardExactReadError, match="missing selected metric result"),
    ):
        DashboardWidgetViewSet()._execute_ch_query_config(
            sample_query_config, workspace, _exact_worker=True
        )


@pytest.mark.django_db
def test_dashboard_worker_keeps_frozen_empty_project_scope_after_project_added(
    organization,
    workspace,
):
    query_config = {
        "project_ids": [],
        "granularity": "day",
        "time_range": {"preset": "30D"},
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "source": "traces",
                "aggregation": "avg",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }
    cache_identity = {
        "workspace_id": str(workspace.id),
        "query_config": json.loads(json.dumps(query_config)),
    }

    # This project did not exist when the API materialized the concrete empty
    # cache identity above. Worker replay must not reinterpret [] as "all".
    Project.no_workspace_objects.create(
        name="Added after cache identity",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )

    builder_configs = []
    analytics = _DashboardFullWindowAnalytics()
    with (
        patch(
            "tracer.views.dashboard.DashboardQueryBuilderV2",
            _recording_dashboard_builder(builder_configs),
        ),
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            return_value=analytics,
        ),
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            _exact_worker=True,
            cache_identity_override=cache_identity,
        )

    assert response.status_code == 200
    assert analytics.calls == []
    assert builder_configs
    assert all(config["project_ids"] == [] for config in builder_configs)
    metric = response.data["result"]["metrics"][0]
    assert metric["query_complete"] is True
    assert metric["query_status"] == "complete"


@pytest.mark.django_db
def test_dashboard_dataset_worker_replays_internal_concrete_scope(
    organization,
    workspace,
    user,
):
    dataset = Dataset.no_workspace_objects.create(
        name="Worker dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    query_config = {
        "project_ids": [],
        "dataset_ids": [str(dataset.id)],
        "granularity": "day",
        "time_range": {"preset": "30D"},
        "metrics": [
            {
                "id": "row_count",
                "name": "row_count",
                "type": "system_metric",
                "source": "datasets",
                "aggregation": "count",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }
    builder_configs = []
    analytics = _DashboardFullWindowAnalytics()

    with (
        patch(
            "tracer.views.dashboard.DatasetQueryBuilder",
            _recording_dashboard_builder(builder_configs),
        ),
        patch("tracer.views.dashboard.get_clickhouse_client", return_value=object()),
        patch(
            "tracer.views.dashboard.AnalyticsQueryService",
            return_value=analytics,
        ) as analytics_cls,
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            _exact_worker=True,
            cache_identity_override={
                "workspace_id": str(workspace.id),
                "query_config": query_config,
            },
        )

    assert response.status_code == 200
    analytics_cls.assert_called_once_with(
        ch_client=ANY,
        read_timeout_ceiling_ms=settings.GRAPH_BACKGROUND_WALL_MS,
    )
    assert len(analytics.calls) == 1
    assert any(
        config.get("dataset_ids") == [str(dataset.id)] for config in builder_configs
    )
    assert response.data["result"]["query_complete"] is True

    # dataset_ids remains internal cache state; the public contract stays
    # strict and rejects clients that try to submit it directly.
    public_response = DashboardWidgetViewSet()._execute_ch_query_config(
        query_config,
        workspace,
    )
    assert public_response.status_code == 400


@pytest.mark.django_db
def test_dashboard_dataset_worker_keeps_frozen_empty_scope_after_dataset_added(
    organization,
    workspace,
    user,
):
    query_config = {
        "project_ids": [],
        "dataset_ids": [],
        "granularity": "day",
        "time_range": {"preset": "30D"},
        "metrics": [
            {
                "id": "row_count",
                "name": "row_count",
                "type": "system_metric",
                "source": "datasets",
                "aggregation": "count",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }
    cache_identity = {
        "workspace_id": str(workspace.id),
        "query_config": json.loads(json.dumps(query_config)),
    }
    Dataset.no_workspace_objects.create(
        name="Added after cache identity",
        organization=organization,
        workspace=workspace,
        user=user,
    )

    builder_configs = []
    analytics = _DashboardFullWindowAnalytics()
    with (
        patch(
            "tracer.views.dashboard.DatasetQueryBuilder",
            _recording_dashboard_builder(builder_configs),
        ),
        patch("tracer.views.dashboard.get_clickhouse_client", return_value=object()),
        patch(
            "tracer.views.dashboard.AnalyticsQueryService",
            return_value=analytics,
        ),
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            _exact_worker=True,
            cache_identity_override=cache_identity,
        )

    assert response.status_code == 200
    assert analytics.calls == []
    assert builder_configs
    assert all(config["dataset_ids"] == [] for config in builder_configs)
    metric = response.data["result"]["metrics"][0]
    assert metric["query_complete"] is True
    assert metric["query_status"] == "complete"


@pytest.mark.django_db
def test_dashboard_dataset_worker_includes_authorized_legacy_null_dataset(
    organization,
    workspace,
    user,
):
    legacy_dataset = Dataset.no_workspace_objects.create(
        name="Legacy null dataset",
        organization=organization,
        workspace=workspace,
        user=user,
    )
    Dataset.no_workspace_objects.filter(id=legacy_dataset.id).update(workspace=None)
    legacy_dataset.refresh_from_db()
    assert legacy_dataset.workspace_id is None

    query_config = {
        "project_ids": [],
        "dataset_ids": [str(legacy_dataset.id)],
        "granularity": "day",
        "time_range": {"preset": "30D"},
        "metrics": [
            {
                "id": "row_count",
                "name": "row_count",
                "type": "system_metric",
                "source": "datasets",
                "aggregation": "count",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }
    builder_configs = []
    built_queries = []

    class RecordingRealDatasetBuilder(DatasetQueryBuilder):
        def __init__(self, config):
            super().__init__(config)
            builder_configs.append(config)

        def build_metric_query(self, metric):
            sql, params = super().build_metric_query(metric)
            built_queries.append((sql, params))
            return sql, params

        def format_results(self, metric_results, **_kwargs):
            return {
                "metrics": [metric_info for metric_info, _rows in metric_results],
                "time_range": self.config["time_range"],
                "granularity": self.config["granularity"],
            }

    analytics = _DashboardFullWindowAnalytics()
    with (
        patch(
            "tracer.views.dashboard.DatasetQueryBuilder",
            RecordingRealDatasetBuilder,
        ),
        patch("tracer.views.dashboard.get_clickhouse_client", return_value=object()),
        patch(
            "tracer.views.dashboard.AnalyticsQueryService",
            return_value=analytics,
        ),
    ):
        response = DashboardWidgetViewSet()._execute_ch_query_config(
            query_config,
            workspace,
            _exact_worker=True,
            cache_identity_override={
                "workspace_id": str(workspace.id),
                "query_config": query_config,
            },
        )

    assert response.status_code == 200
    assert len(analytics.calls) == 1
    assert built_queries
    sql, params = built_queries[0]
    assert "c.dataset_id IN %(dataset_ids)s" in sql
    assert "workspace_id = toUUID(%(workspace_id)s)" not in sql
    assert params["dataset_ids"] == [str(legacy_dataset.id)]
    assert any(config.get("workspace_id") == "" for config in builder_configs)


def test_join_alias_prefixing_never_rewrites_quoted_customer_data():
    clause = (
        "project_id IN %(project_ids)s "
        "AND start_time >= %(start_date)s "
        "AND created_at >= %(start_date)s - INTERVAL 1 DAY "
        "AND parent_span_id = '' "
        "AND marker = 'project_id / start_time / created_at / parent_span_id' "
        "AND escaped = 'it''s _peerdb_is_deleted'"
    )

    prefixed = _prefix_spans_columns(clause)

    assert "s.project_id IN %(project_ids)s" in prefixed
    assert "s.start_time >= %(start_date)s" in prefixed
    assert "s.created_at >= %(start_date)s - INTERVAL 1 DAY" in prefixed
    assert "s.parent_span_id = ''" in prefixed
    assert "'project_id / start_time / created_at / parent_span_id'" in prefixed
    assert "'it''s _peerdb_is_deleted'" in prefixed


def _get_metrics_with_annotation_labels(auth_client, project_id, label_ids):
    """Force a fresh catalog and model the authoritative label-source read."""

    source = MagicMock()
    source.label_ids_for_project.return_value = [str(value) for value in label_ids]
    source_class = MagicMock(return_value=source)
    with (
        patch(
            "tracer.services.dashboard_metrics_catalog.cache.get",
            return_value=None,
        ),
        patch("tracer.services.dashboard_metrics_catalog.cache.set"),
        patch(
            "tracer.services.dashboard_metrics_catalog.AnnotationLabelScoresProjectPG",
            source_class,
        ) as direct_source_class,
        patch(
            "tracer.services.dashboard_metrics_catalog."
            "V2AnalyticsQueryService.get_span_attribute_keys_ch_for_projects",
            return_value=[],
        ),
    ):
        response = auth_client.get(
            f"/tracer/dashboard/metrics/?project_ids={project_id}"
        )
    direct_source_class.assert_called_once_with()
    source.label_ids_for_project.assert_called_once_with(str(project_id))
    return response


def _eval_dimension_filter(column_id, filter_op, filter_value):
    """A Dataset / Eval Source filter exactly as the widget editor sends it."""
    return {
        "column_id": column_id,
        "property_id": f"system_attribute:all:{column_id}",
        "display_name": column_id.replace("_", " ").title(),
        "source": "all",
        "filter_config": {
            "filter_type": "text",
            "filter_op": filter_op,
            "filter_value": filter_value,
            "col_type": "SYSTEM_METRIC",
        },
    }


@pytest.fixture
def isolated_eval_usage_analytics():
    """Real CH25 executor over test-owned eval usage and dataset tables."""

    from tracer.services.clickhouse.client import ClickHouseClient
    from tracer.services.clickhouse.query_service import AnalyticsQueryService
    from tracer.services.clickhouse.schema import (
        CDC_MODEL_HUB_DATASET,
        CDC_USAGE_APICALLLOG,
        _to_single_node_engine,
    )
    from tracer.services.clickhouse.v2 import get_v2_config

    config = get_v2_config()
    client = ClickHouseClient(
        host=config["host"],
        port=config["tcp_port"],
        user=config["user"],
        password=config["password"],
        database=config["database"],
    )
    suffix = uuid.uuid4().hex[:12]
    table = f"_test_dashboard_eval_usage_{suffix}"
    dataset_table = f"_test_dashboard_eval_datasets_{suffix}"
    try:
        client.execute(
            _to_single_node_engine(CDC_USAGE_APICALLLOG).replace(
                "CREATE TABLE IF NOT EXISTS usage_apicalllog",
                f"CREATE TABLE {table}",
            )
        )
        client.execute(
            _to_single_node_engine(CDC_MODEL_HUB_DATASET).replace(
                "CREATE TABLE IF NOT EXISTS model_hub_dataset",
                f"CREATE TABLE {dataset_table}",
            )
        )
    except Exception:
        client.execute(f"DROP TABLE IF EXISTS {table}")
        client.close()
        raise

    delegate = AnalyticsQueryService()
    delegate._ch_client = client

    class IsolatedEvalUsageAnalytics:
        def __init__(self):
            self.ch_client = client
            self.usage_table = table
            self.dataset_table = dataset_table

        def execute_ch_query(self, query, params=None, timeout_ms=10000, settings=None):
            assert "usage_apicalllog" in query
            return delegate.execute_ch_query(
                query.replace("usage_apicalllog", table).replace(
                    "model_hub_dataset", dataset_table
                ),
                params,
                timeout_ms=timeout_ms,
                settings=settings,
            )

    try:
        yield IsolatedEvalUsageAnalytics()
    finally:
        client.execute(f"DROP TABLE IF EXISTS {table}")
        client.execute(f"DROP TABLE IF EXISTS {dataset_table}")
        client.close()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def dashboard(db, workspace, user):
    return Dashboard.objects.create(
        workspace=workspace,
        name="Test Dashboard",
        description="A test dashboard",
        created_by=user,
        updated_by=user,
    )


@pytest.fixture
def dashboard_widget(db, dashboard, user):
    return DashboardWidget.objects.create(
        dashboard=dashboard,
        name="Latency Chart",
        position=0,
        width=6,
        height=4,
        query_config={
            "project_ids": [str(uuid.uuid4())],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        },
        chart_config={"chart_type": "line"},
        created_by=user,
    )


@pytest.fixture
def sample_query_config():
    return {
        "project_ids": [str(uuid.uuid4())],
        "allow_sampled": True,
        "granularity": "day",
        "time_range": {"preset": "7D"},
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
        "filters": [],
        "breakdowns": [],
    }


def _build_v2_metric_for_snapshot_mode(query_config, *, latest_state):
    """Build one metric while making the test's snapshot contract explicit."""

    builder = DashboardQueryBuilderV2(query_config)
    metric = builder.metrics[0]
    sql, params = builder._build_metric_query_for_snapshot_mode(
        metric,
        latest_state=latest_state,
    )
    return sql, params, builder.metric_info(metric)


# ===========================================================================
# Dashboard CRUD API
# ===========================================================================


class TestDashboardCRUD:
    @pytest.mark.django_db
    def test_create_dashboard(self, auth_client, workspace):
        response = auth_client.post(
            "/tracer/dashboard/",
            {"name": "My Dashboard", "description": "Test description"},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "My Dashboard"
        assert data["description"] == "Test description"
        assert data["id"] is not None

    @pytest.mark.django_db
    def test_create_dashboard_empty_name_rejected(self, auth_client):
        response = auth_client.post(
            "/tracer/dashboard/",
            {"name": "", "description": "No name"},
            format="json",
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_list_dashboards(self, auth_client, dashboard):
        response = auth_client.get("/tracer/dashboard/")
        assert response.status_code == 200
        data = response.json()["result"]
        assert len(data) >= 1
        names = [d["name"] for d in data]
        assert "Test Dashboard" in names

    @pytest.mark.django_db
    def test_retrieve_dashboard(self, auth_client, dashboard, dashboard_widget):
        response = auth_client.get(f"/tracer/dashboard/{dashboard.id}/")
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Test Dashboard"
        assert "widgets" in data
        assert len(data["widgets"]) == 1

    @pytest.mark.django_db
    def test_update_dashboard(self, auth_client, dashboard):
        response = auth_client.put(
            f"/tracer/dashboard/{dashboard.id}/",
            {"name": "Updated Dashboard", "description": "Updated desc"},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Updated Dashboard"

    @pytest.mark.django_db
    def test_partial_update_dashboard(self, auth_client, dashboard):
        response = auth_client.patch(
            f"/tracer/dashboard/{dashboard.id}/",
            {"name": "Patched Name"},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Patched Name"
        assert data["description"] == "A test dashboard"

    @pytest.mark.django_db
    def test_delete_dashboard(self, auth_client, dashboard, dashboard_widget):
        response = auth_client.delete(f"/tracer/dashboard/{dashboard.id}/")
        assert response.status_code == 200
        dashboard.refresh_from_db()
        dashboard_widget.refresh_from_db()
        assert dashboard.deleted is True
        assert dashboard.deleted_at is not None
        assert dashboard_widget.deleted is True
        assert dashboard_widget.deleted_at is not None

    @pytest.mark.django_db
    def test_deleted_dashboard_not_in_list(self, auth_client, dashboard):
        dashboard.deleted = True
        dashboard.save()
        response = auth_client.get("/tracer/dashboard/")
        assert response.status_code == 200
        data = response.json()["result"]
        ids = [d["id"] for d in data]
        assert str(dashboard.id) not in ids

    @pytest.mark.django_db
    def test_list_dashboard_has_widget_count(
        self, auth_client, dashboard, dashboard_widget
    ):
        response = auth_client.get("/tracer/dashboard/")
        assert response.status_code == 200
        data = response.json()["result"]
        d = next(item for item in data if item["id"] == str(dashboard.id))
        assert d["widget_count"] == 1


# ===========================================================================
# DashboardWidget CRUD API
# ===========================================================================


class TestDashboardWidgetCRUD:
    @pytest.mark.django_db
    def test_create_widget(self, auth_client, dashboard):
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/",
            {
                "name": "New Widget",
                "position": 0,
                "width": 12,
                "height": 6,
                "query_config": {"metrics": [], "project_ids": []},
                "chart_config": {},
            },
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "New Widget"
        assert data["width"] == 12

    @pytest.mark.django_db
    def test_a_chart_says_which_aggregation_it_uses(
        self, auth_client, dashboard, sample_query_config
    ):
        """ "Cost per model" without one shows the average of a call."""
        [given] = sample_query_config["metrics"]
        given["aggregation"] = "sum"
        silent = {"id": "cost", "name": "cost", "type": "system_metric"}
        sample_query_config["metrics"].append(silent)
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/",
            {"name": "Cost per model", "query_config": sample_query_config},
            format="json",
        )
        assert response.status_code == 200, response.json()
        answered = response.json()["result"]["query_config"]["metrics"]
        assert answered == [given, {**silent, "aggregation": "avg"}]
        stored = DashboardWidget.objects.get(id=response.json()["result"]["id"])
        assert stored.query_config["metrics"] == answered

    @pytest.mark.django_db
    @pytest.mark.parametrize("second", ["avg", None], ids=["equal", "silent"])
    def test_a_chart_may_hold_a_metric_twice(
        self, auth_client, dashboard, dashboard_widget, sample_query_config, second
    ):
        """The editor adds "Cost" a second time without a word."""
        cost = {
            "id": "cost",
            "name": "cost",
            "display_name": "Cost",
            "type": "system_metric",
            "source": "traces",
        }
        first = {**cost, "aggregation": "avg"}
        again = {**cost, **({"aggregation": second} if second else {})}
        sample_query_config["metrics"] = [first, again]
        url = f"/tracer/dashboard/{dashboard.id}/widgets/"
        made = auth_client.post(
            url, {"name": "Cost", "query_config": sample_query_config}, format="json"
        )
        changed = auth_client.patch(
            f"{url}{dashboard_widget.id}/",
            {"query_config": sample_query_config},
            format="json",
        )
        for response in (made, changed):
            assert response.status_code == 200, response.json()
            metrics = response.json()["result"]["query_config"]["metrics"]
            assert metrics == [first, first]

    @pytest.mark.django_db
    def test_create_widget_default_name(self, auth_client, dashboard):
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/",
            {
                "position": 0,
                "query_config": {},
                "chart_config": {},
            },
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Untitled"

    @pytest.mark.django_db
    def test_create_widget_invalid_width(self, auth_client, dashboard):
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/",
            {
                "name": "Too Wide",
                "position": 0,
                "width": 15,
                "query_config": {},
                "chart_config": {},
            },
            format="json",
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_update_widget(self, auth_client, dashboard, dashboard_widget):
        response = auth_client.patch(
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/",
            {"name": "Updated Widget"},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Updated Widget"

    @pytest.mark.django_db
    def test_put_widget_replaces_fields(
        self, auth_client, dashboard, dashboard_widget, sample_query_config
    ):
        response = auth_client.put(
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/",
            {
                "name": "Fully Updated Widget",
                "description": "Full update description",
                "position": 2,
                "width": 7,
                "height": 6,
                "query_config": sample_query_config,
                "chart_config": {"chart_type": "bar", "show_legend": False},
            },
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == "Fully Updated Widget"
        assert data["description"] == "Full update description"
        assert data["position"] == 2
        assert data["width"] == 7
        assert data["height"] == 6
        assert data["query_config"]["metrics"][0]["name"] == "latency"
        assert data["chart_config"]["chart_type"] == "bar"

        dashboard_widget.refresh_from_db()
        assert dashboard_widget.name == "Fully Updated Widget"
        assert dashboard_widget.query_config["metrics"][0]["name"] == "latency"
        assert dashboard_widget.chart_config["chart_type"] == "bar"

    @pytest.mark.django_db
    def test_put_widget_wrong_dashboard_not_found(
        self, auth_client, dashboard, dashboard_widget, user
    ):
        other_dashboard = Dashboard.objects.create(
            workspace=dashboard.workspace,
            name="Other Dashboard",
            description="Other",
            created_by=user,
            updated_by=user,
        )
        response = auth_client.put(
            f"/tracer/dashboard/{other_dashboard.id}/widgets/{dashboard_widget.id}/",
            {
                "name": "Should Not Mutate",
                "position": 1,
                "width": 6,
                "height": 4,
                "query_config": {},
                "chart_config": {},
            },
            format="json",
        )
        assert response.status_code == 404
        dashboard_widget.refresh_from_db()
        assert dashboard_widget.name == "Latency Chart"

    @pytest.mark.django_db
    def test_put_widget_under_deleted_dashboard_not_found(
        self, auth_client, dashboard, dashboard_widget
    ):
        dashboard.deleted = True
        dashboard.save(update_fields=["deleted"])

        response = auth_client.put(
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/",
            {
                "name": "Should Not Mutate",
                "position": 1,
                "width": 6,
                "height": 4,
                "query_config": {},
                "chart_config": {},
            },
            format="json",
        )
        assert response.status_code == 404
        dashboard_widget.refresh_from_db()
        assert dashboard_widget.name == "Latency Chart"

    @pytest.mark.django_db
    def test_delete_widget(self, auth_client, dashboard, dashboard_widget):
        response = auth_client.delete(
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/"
        )
        assert response.status_code == 200
        dashboard_widget.refresh_from_db()
        assert dashboard_widget.deleted is True

    @pytest.mark.django_db
    def test_create_widget_for_nonexistent_dashboard(self, auth_client):
        fake_id = uuid.uuid4()
        response = auth_client.post(
            f"/tracer/dashboard/{fake_id}/widgets/",
            {"name": "Orphan", "query_config": {}, "chart_config": {}},
            format="json",
        )
        assert response.status_code == 404


class TestWidgetReadEndpoints:
    """GET /dashboard/<pk>/widgets/ (list) and /widgets/<pk>/ (retrieve).

    The web app never calls these two reads (widgets load embedded in the
    dashboard-detail payload), but they are publicly reachable API, so they
    carry a basic happy-path + not-found + workspace-isolation contract.
    """

    @pytest.mark.django_db
    def test_list_returns_dashboard_widgets(
        self, auth_client, dashboard, dashboard_widget
    ):
        response = auth_client.get(f"/tracer/dashboard/{dashboard.id}/widgets/")
        assert response.status_code == 200
        assert str(dashboard_widget.id) in response.content.decode()

    @pytest.mark.django_db
    def test_list_empty_dashboard_returns_ok(self, auth_client, dashboard):
        response = auth_client.get(f"/tracer/dashboard/{dashboard.id}/widgets/")
        assert response.status_code == 200
        body = response.json()
        assert body["count"] == 0
        assert body["results"] == []

    @pytest.mark.django_db
    def test_retrieve_returns_single_widget(
        self, auth_client, dashboard, dashboard_widget
    ):
        response = auth_client.get(
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/"
        )
        assert response.status_code == 200
        body = response.content.decode()
        assert str(dashboard_widget.id) in body
        assert dashboard_widget.name in body

    @pytest.mark.django_db
    def test_retrieve_nonexistent_widget_returns_404(self, auth_client, dashboard):
        response = auth_client.get(
            f"/tracer/dashboard/{dashboard.id}/widgets/{uuid.uuid4()}/"
        )
        assert response.status_code == 404

    @pytest.mark.django_db
    def test_reads_isolate_other_workspace_widgets(
        self, auth_client, organization, user
    ):
        other_ws = Workspace.objects.create(
            name="Other workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        other_dash = Dashboard.objects.create(
            workspace=other_ws,
            name="Other WS Dashboard",
            created_by=user,
            updated_by=user,
        )
        other_widget = DashboardWidget.objects.create(
            dashboard=other_dash,
            name="Secret Chart",
            position=0,
            width=6,
            height=4,
            query_config={},
            chart_config={},
            created_by=user,
        )
        # List must not leak another workspace's widgets.
        list_resp = auth_client.get(f"/tracer/dashboard/{other_dash.id}/widgets/")
        assert list_resp.status_code == 200
        assert str(other_widget.id) not in list_resp.content.decode()
        # The widget itself is not retrievable across the workspace boundary.
        detail_resp = auth_client.get(
            f"/tracer/dashboard/{other_dash.id}/widgets/{other_widget.id}/"
        )
        assert detail_resp.status_code == 404


# ===========================================================================
# Metrics Discovery Endpoint
# ===========================================================================


class TestMetricsEndpoint:
    def test_catalog_dataset_column_uses_exact_column_value_adapter(self):
        from tracer.views.dashboard import DashboardViewSet

        dataset_id = "11111111-1111-4111-8111-111111111111"
        column_id = "22222222-2222-4222-8222-222222222222"
        request = SimpleNamespace(
            workspace=SimpleNamespace(id="workspace-1"),
            validated_query_data={
                "property_id": f"dataset_column:{column_id}",
                "metric_name": column_id,
                "metric_type": "custom_column",
                "source": "datasets",
                "project_ids": [],
                "search": "",
            },
        )
        view = DashboardViewSet()
        sentinel = object()
        deadline = MagicMock()
        view._filter_values_dataset_column = MagicMock(return_value=sentinel)

        with (
            patch(
                "tracer.views.dashboard.ReadDeadline.start",
                return_value=deadline,
            ),
            patch(
                "tracer.views.dashboard._run_filter_value_pg_read",
                return_value=dataset_id,
            ),
        ):
            response = inspect.unwrap(DashboardViewSet.filter_values)(view, request)

        assert response is sentinel
        view._filter_values_dataset_column.assert_called_once_with(
            request,
            dataset_id=dataset_id,
            column_id=column_id,
            query_params=request.validated_query_data,
            deadline=deadline,
        )

    @pytest.mark.django_db
    def test_dataset_native_values_use_remaining_wall_and_result_ceiling(
        self, organization, workspace
    ):
        from tracer.services import dataset_filter_values
        from tracer.views.dashboard import (
            _FINITE_NATIVE_FILTER_VALUE_MAX_RESULT_BYTES,
            DashboardViewSet,
        )

        Dataset.objects.create(
            name="dataset-a", organization=organization, workspace=workspace
        )
        deadline = MagicMock()
        deadline.remaining_ms.return_value = 321
        request = SimpleNamespace(
            user=SimpleNamespace(pk="user-1"),
            organization=SimpleNamespace(pk="org-1"),
            workspace=workspace,
            auth=None,
        )
        run_statements = dataset_filter_values._read
        statements = []

        def observed_statements(deadline, wall_ms, read):
            def observed_read(fetch):
                def observed_fetch(sql, params):
                    rows = fetch(sql, params)
                    (setting,) = fetch(
                        "SELECT current_setting('statement_timeout') AS timeout", {}
                    )
                    statements.append((setting["timeout"], params))
                    return rows

                return read(observed_fetch)

            return run_statements(deadline, wall_ms, observed_read)

        with patch.object(
            dataset_filter_values, "_read", side_effect=observed_statements
        ):
            response = DashboardViewSet()._filter_values_dataset(
                request,
                "dataset",
                "system_metric",
                query_params={"page_size": 10, "search": ""},
                deadline=deadline,
            )

        assert response.status_code == 200
        assert response.data["result"]["values"] == [
            {"value": "dataset-a", "label": "dataset-a"}
        ]
        [(timeout, params)] = statements
        assert timeout == "321ms"
        assert params["result_limit"] == 5_001
        assert (
            params["max_result_bytes"] == _FINITE_NATIVE_FILTER_VALUE_MAX_RESULT_BYTES
        )
        assert params["workspace_id"] == workspace.id
        assert params["organization_id"] == organization.id

    def test_dataset_native_values_do_not_relabel_programming_errors_as_retryable(self):
        from django.db import OperationalError, ProgrammingError

        from tracer.services import dataset_filter_values
        from tracer.services.postgres_read_policy import ApplicationPostgresReadError
        from tracer.views.dashboard import DashboardViewSet

        deadline = MagicMock()
        deadline.remaining_ms.return_value = 321
        request = SimpleNamespace(
            workspace=SimpleNamespace(id="workspace-1", organization_id="org-1")
        )

        def read_values(error):
            with patch.object(dataset_filter_values, "_read", side_effect=error):
                return DashboardViewSet()._filter_values_dataset(
                    request,
                    "dataset",
                    "system_metric",
                    query_params={"page_size": 10, "search": ""},
                    deadline=deadline,
                )

        for defect in (
            RuntimeError("broken query builder"),
            ProgrammingError('relation "model_hub_dataset" does not exist'),
        ):
            response = read_values(defect)
            assert response.status_code == 500
            assert response.data["code"] == "server_error"
        # A PostgreSQL statement_timeout surfaces as an OperationalError, and a
        # connection lost under the read policy's own SET statements as an
        # ApplicationPostgresReadError.
        for unavailable in (
            OperationalError("canceling statement"),
            ApplicationPostgresReadError("read control unavailable"),
        ):
            response = read_values(unavailable)
            assert response.status_code == 503
            assert response.data["code"] == "service_unavailable"

    def test_native_value_vocabularies_use_signed_fixed_size_pages(self):
        from tracer.views.dashboard import DashboardViewSet

        request = SimpleNamespace(
            user=SimpleNamespace(pk="user-1"),
            organization=SimpleNamespace(pk="org-1"),
            workspace=SimpleNamespace(pk="workspace-1"),
            auth=None,
        )
        values = [
            {"value": "alpha", "label": "alpha"},
            {"value": "beta", "label": "beta"},
            {"value": "gamma", "label": "gamma"},
        ]
        view = DashboardViewSet()
        first = view._finite_native_filter_values_response(
            request,
            query_params={"page_size": 2, "search": ""},
            values=values,
            query={"source": "simulation", "metric_name": "status"},
        )
        first_payload = first.data["result"]

        assert first.status_code == 200
        assert first_payload["values"] == values[:2]
        assert first_payload["query_complete"] is True
        assert first_payload["has_more"] is True
        assert first_payload["next_cursor"]

        second = view._finite_native_filter_values_response(
            request,
            query_params={
                "page_size": 2,
                "search": "",
                "cursor": first_payload["next_cursor"],
            },
            values=values,
            query={"source": "simulation", "metric_name": "status"},
        )
        second_payload = second.data["result"]

        assert second.status_code == 200
        assert second_payload["values"] == values[2:]
        assert second_payload["has_more"] is False
        assert second_payload["next_cursor"] is None

    def test_native_value_cursor_rejects_vocabulary_drift(self):
        from tracer.views.dashboard import DashboardViewSet

        request = SimpleNamespace(
            user=SimpleNamespace(pk="user-1"),
            organization=SimpleNamespace(pk="org-1"),
            workspace=SimpleNamespace(pk="workspace-1"),
            auth=None,
        )
        view = DashboardViewSet()
        first = view._finite_native_filter_values_response(
            request,
            query_params={"page_size": 1, "search": ""},
            values=[
                {"value": "alpha", "label": "alpha"},
                {"value": "beta", "label": "beta"},
            ],
            query={"source": "datasets", "metric_name": "dataset"},
        )

        changed = view._finite_native_filter_values_response(
            request,
            query_params={
                "page_size": 1,
                "search": "",
                "cursor": first.data["result"]["next_cursor"],
            },
            values=[
                {"value": "alpha", "label": "alpha"},
                {"value": "changed", "label": "changed"},
            ],
            query={"source": "datasets", "metric_name": "dataset"},
        )

        assert changed.status_code == 400

    def test_native_value_vocabularies_refuse_oversized_success(self):
        from tracer.views.dashboard import (
            _LEGACY_NATIVE_FILTER_VALUE_MAX,
            DashboardViewSet,
        )

        request = SimpleNamespace()
        values = [
            {"value": str(index), "label": str(index)}
            for index in range(_LEGACY_NATIVE_FILTER_VALUE_MAX + 1)
        ]
        response = DashboardViewSet()._finite_native_filter_values_response(
            request,
            query_params={"search": ""},
            values=values,
            query={"source": "datasets", "metric_name": "dataset"},
        )

        assert response.status_code == 422
        assert response.data["code"] == "filter_value_inventory_too_broad"
        assert response.data["message"] == get_error_message(
            "FILTER_VALUE_INVENTORY_TOO_BROAD"
        )

    def test_dashboard_eval_config_registry_id_resolves_to_its_template(self):
        config_id = "11111111-1111-4111-8111-111111111111"
        template_id = "22222222-2222-4222-8222-222222222222"

        class _ConfigQuery:
            def __init__(self):
                self.filters = []

            def filter(self, **kwargs):
                self.filters.append(kwargs)
                return self

            def values_list(self, *_args, **_kwargs):
                return self

            def first(self):
                return template_id

        query = _ConfigQuery()
        builder = DashboardQueryBuilder(
            {
                "organization_id": "org-1",
                "workspace_id": "workspace-1",
                "project_ids": ["project-1"],
            }
        )
        with patch("tracer.models.custom_eval_config.CustomEvalConfig.objects", query):
            resolved = builder._resolve_eval_template_identity(
                {"property_id": f"eval_config:{config_id}"}, config_id
            )

        assert resolved == template_id
        assert any(filters.get("id") == config_id for filters in query.filters)
        assert any(
            filters.get("project_id__in") == ["project-1"] for filters in query.filters
        )

    def test_dashboard_eval_template_identity_accepts_only_same_org_or_global_system(
        self,
    ):
        template_id = "22222222-2222-4222-8222-222222222222"

        class _TemplateQuery:
            def __init__(self):
                self.filters = []

            def filter(self, *args, **kwargs):
                self.filters.append((args, kwargs))
                return self

            def values_list(self, *_args, **_kwargs):
                return self

            def first(self):
                return template_id

        query = _TemplateQuery()
        builder = DashboardQueryBuilder(
            {
                "organization_id": "org-1",
                "workspace_id": "workspace-1",
                "project_ids": [],
            }
        )
        with patch(
            "model_hub.models.evals_metric.EvalTemplate.no_workspace_objects",
            query,
        ):
            resolved = builder._resolve_eval_template_identity(
                {"property_id": f"eval_template:{template_id}"}, template_id
            )

        assert resolved == template_id
        assert query.filters[0] == (
            (),
            {"id": template_id, "deleted": False},
        )
        tenant_scope = repr(query.filters[1][0][0])
        assert "organization_id" in tenant_scope
        assert "org-1" in tenant_scope
        assert "organization_id__isnull" in tenant_scope
        assert "owner" in tenant_scope
        assert "system" in tenant_scope

    def test_metrics_catalog_contract_keeps_runtime_registry_adapter_fields(self):
        from tracer.serializers.dashboard import DashboardMetricCatalogItemSerializer

        serializer = DashboardMetricCatalogItemSerializer(
            data={
                "name": "config-id",
                "property_id": "eval_config:config-id",
                "property_kind": "eval_config",
                "category": "eval_metric",
                "source": "all",
                "eval_template_id": "22222222-2222-4222-8222-222222222222",
                "role": "metric",
            }
        )
        assert serializer.is_valid(), serializer.errors
        assert str(serializer.validated_data["eval_template_id"]) == (
            "22222222-2222-4222-8222-222222222222"
        )
        assert serializer.validated_data["role"] == "metric"

    def test_property_registry_identities_keep_system_and_customer_keys_distinct(self):
        from tracer.services.dashboard_metrics_catalog import (
            _annotate_property_registry_identity,
        )

        metrics = _annotate_property_registry_identity(
            [
                {
                    "name": "model",
                    "category": "system_metric",
                    "source": "traces",
                },
                {"name": "model", "category": "custom_attribute"},
                {"name": "template-id", "category": "eval_metric"},
                {
                    "name": "config-id",
                    "category": "eval_metric",
                    "_property_kind": "eval_config",
                },
                {"name": "label-id", "category": "annotation_metric"},
                {"name": "column-id", "category": "custom_column"},
            ]
        )

        assert [metric["property_id"] for metric in metrics] == [
            "system_attribute:traces:model",
            "custom_attribute:model",
            "eval_template:template-id",
            "eval_config:config-id",
            "annotation:label-id",
            "dataset_column:column-id",
        ]
        assert metrics[0]["property_id"] != metrics[1]["property_id"]

    def test_property_registry_id_routes_to_native_filter_value_adapter(self):
        from tracer.serializers.dashboard import DashboardFilterValuesQuerySerializer

        serializer = DashboardFilterValuesQuerySerializer(
            data={
                "property_id": "system_attribute:traces:model",
                "source": "traces",
                "page_size": 10,
            }
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["metric_name"] == "model"
        assert serializer.validated_data["metric_type"] == "system_metric"
        assert serializer.validated_data["source"] == "traces"

        voice_transport = DashboardFilterValuesQuerySerializer(
            data={
                "property_id": "system_attribute:voice_calls:call_status",
                "source": "traces",
            }
        )
        assert voice_transport.is_valid(), voice_transport.errors
        assert voice_transport.validated_data["metric_name"] == "call_status"

        wrong_source = DashboardFilterValuesQuerySerializer(
            data={
                "property_id": "system_attribute:traces:model",
                "source": "sessions",
            }
        )
        assert not wrong_source.is_valid()
        assert "property_id" in wrong_source.errors

        legacy = DashboardFilterValuesQuerySerializer(
            data={
                "metric_name": "model",
                "metric_type": "system_metric",
                "source": "sessions",
            }
        )
        assert legacy.is_valid(), legacy.errors

        legacy_registry_id = DashboardFilterValuesQuerySerializer(
            data={"property_id": "eval:legacy-id", "source": "traces"}
        )
        assert legacy_registry_id.is_valid(), legacy_registry_id.errors
        assert legacy_registry_id.validated_data["metric_type"] == "eval_metric"
        assert legacy_registry_id.validated_data["_property_kind"] == "eval"

        eval_config = DashboardFilterValuesQuerySerializer(
            data={"property_id": "eval_config:config-id", "source": "traces"}
        )
        assert eval_config.is_valid(), eval_config.errors
        assert eval_config.validated_data["_property_kind"] == "eval_config"

        eval_template = DashboardFilterValuesQuerySerializer(
            data={"property_id": "eval_template:template-id", "source": "traces"}
        )
        assert eval_template.is_valid(), eval_template.errors
        assert eval_template.validated_data["_property_kind"] == "eval_template"

        conflicting = DashboardFilterValuesQuerySerializer(
            data={
                "property_id": "custom_attribute:model",
                "metric_name": "other",
            }
        )
        assert not conflicting.is_valid()
        assert "metric_name" in conflicting.errors

    def test_eval_filter_values_never_guess_between_config_and_template_ids(self):
        """eval_config and eval_template resolve by their OWN id, never each other's.

        This guards a real correctness property: two different families can
        carry the same UUID, so resolving an ``eval_config:<uuid>`` request
        against the template family (or vice versa) would silently return
        another object's choices.

        The assertions target ``CurrentDefinitionSource.resolve`` because that
        is where resolution now lives. ``filter_values`` routes eval and
        annotation property kinds there before reaching the legacy
        ``CustomEvalConfig`` lookup, so stubbing that model -- as this test did
        previously -- no longer observes the code under test. The guarantee is
        now stronger than the path it replaced: the old code fell back to
        ``eval_template_id`` when a config lookup missed, and this one never
        falls back at all.
        """
        from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
            CurrentDefinitionSource,
        )

        metric_id = "11111111-1111-4111-8111-111111111111"
        scope = {
            "organization_id": "org-1",
            "workspace_id": "workspace-1",
            "project_ids": ("project-1",),
        }
        seen = []

        class _Recorder:
            """Stands in for one family's queryset and records its lookups."""

            def __init__(self, kind):
                self.kind = kind

            def filter(self, **kwargs):
                seen.append((self.kind, kwargs))
                return self

            def values(self, *_fields):
                return self

            def first(self):
                return None

        def families(_self, _scope, _query):
            # (…, primary, …, kind, queryset, fields, convert)
            return [
                (
                    "",
                    "",
                    "evals",
                    "",
                    "eval_config",
                    _Recorder("eval_config"),
                    ("id",),
                    lambda row: row,
                ),
                (
                    "",
                    "",
                    "evals",
                    "",
                    "eval_template",
                    _Recorder("eval_template"),
                    ("id",),
                    lambda row: row,
                ),
            ]

        source = CurrentDefinitionSource(
            deadline=SimpleNamespace(remaining_ms=lambda floor_ms=1: 10_000)
        )

        with (
            patch.object(CurrentDefinitionSource, "_families", families),
            patch.object(CurrentDefinitionSource, "_read", lambda _self, read: read()),
        ):
            source.resolve(
                scope=scope, property_id=f"eval_config:{metric_id}", source="evals"
            )
            config_seen = list(seen)
            seen.clear()
            source.resolve(
                scope=scope, property_id=f"eval_template:{metric_id}", source="evals"
            )
            template_seen = list(seen)

        # Each request touches ONLY its own family -- no cross-family guessing.
        assert {kind for kind, _ in config_seen} == {"eval_config"}
        assert {kind for kind, _ in template_seen} == {"eval_template"}

        # Each resolves by primary key, and neither ever reaches for the
        # other family's foreign key.
        for recorded in (config_seen, template_seen):
            assert recorded, "the matching family was never queried"
            assert all(set(kw) == {"id"} for _, kw in recorded)
            assert all(kw["id"] == metric_id for _, kw in recorded)
            assert not any("eval_template_id" in kw for _, kw in recorded)

    def test_property_registry_id_is_bound_to_persisted_filter_family(self):
        from rest_framework import serializers

        from tracer.serializers.filters import FilterItemField

        field = FilterItemField()
        valid = field.run_validation(
            {
                "column_id": "model",
                "property_id": "custom_attribute:model",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "gpt-4.1",
                    "col_type": "SPAN_ATTRIBUTE",
                },
            }
        )
        assert valid["property_id"] == "custom_attribute:model"

        with pytest.raises(serializers.ValidationError, match="col_type"):
            field.run_validation(
                {
                    "column_id": "model",
                    "property_id": "system_attribute:traces:model",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4.1",
                        "col_type": "SPAN_ATTRIBUTE",
                    },
                }
            )

        session_filter = field.run_validation(
            {
                "column_id": "session_id",
                "property_id": "system_attribute:sessions:session",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "session-123",
                    "col_type": "SYSTEM_METRIC",
                },
            }
        )
        assert session_filter["property_id"] == "system_attribute:sessions:session"

        annotation_choice_filter = field.run_validation(
            {
                "column_id": "annotation-id**thumbs_up",
                "property_id": "annotation:annotation-id",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 0,
                    "col_type": "ANNOTATION",
                },
            }
        )
        assert annotation_choice_filter["property_id"] == "annotation:annotation-id"

        eval_choice_filter = field.run_validation(
            {
                "column_id": "eval-config-id**positive",
                "property_id": "eval_config:eval-config-id",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 0,
                    "col_type": "EVAL_METRIC",
                },
            }
        )
        assert eval_choice_filter["property_id"] == "eval_config:eval-config-id"

        with pytest.raises(serializers.ValidationError, match="column_id"):
            field.run_validation(
                {
                    "column_id": "other-eval-config-id**positive",
                    "property_id": "eval_config:eval-config-id",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 0,
                        "col_type": "EVAL_METRIC",
                    },
                }
            )

        with pytest.raises(serializers.ValidationError, match="column_id"):
            field.run_validation(
                {
                    "column_id": "other-annotation-id**thumbs_up",
                    "property_id": "annotation:annotation-id",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 0,
                        "col_type": "ANNOTATION",
                    },
                }
            )

        with pytest.raises(serializers.ValidationError, match="source"):
            field.run_validation(
                {
                    "column_id": "model",
                    "property_id": "system_attribute:traces:model",
                    "source": "sessions",
                    "filter_config": {
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4.1",
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            )

    def test_exact_graph_registry_binding_requires_config_identity_and_source(self):
        from rest_framework import serializers

        from tracer.serializers.filters import ObserveGraphMetricConfigField
        from tracer.utils.property_registry import validate_property_graph_namespace

        field = ObserveGraphMetricConfigField()
        valid = field.run_validation(
            {
                "id": "config-id",
                "type": "EVAL",
                "property_id": "eval_config:config-id",
                "source": "traces",
            }
        )
        assert valid["property_id"] == "eval_config:config-id"

        span_metric = field.run_validation(
            {
                "id": "latency",
                "type": "SYSTEM_METRIC",
                "property_id": "system_attribute:spans:latency",
                "source": "traces",
            }
        )
        assert span_metric["source"] == "traces"
        validate_property_graph_namespace(
            span_metric["property_id"], expected_definition_source="spans"
        )
        with pytest.raises(ValueError, match="graph endpoint"):
            validate_property_graph_namespace(
                span_metric["property_id"], expected_definition_source="traces"
            )

        user_metric = field.run_validation(
            {
                "id": "latency",
                "type": "SYSTEM_METRIC",
                "property_id": "system_attribute:users:latency",
                "source": "sessions",
            }
        )
        assert user_metric["source"] == "sessions"
        with pytest.raises(ValueError, match="graph endpoint"):
            validate_property_graph_namespace(
                user_metric["property_id"], expected_definition_source="sessions"
            )

        for ambiguous_id in ("eval_template:config-id", "eval:config-id"):
            with pytest.raises(serializers.ValidationError, match="exact graph"):
                field.run_validation(
                    {
                        "id": "config-id",
                        "type": "EVAL",
                        "property_id": ambiguous_id,
                        "source": "traces",
                    }
                )

        with pytest.raises(serializers.ValidationError, match="provided together"):
            field.run_validation(
                {
                    "id": "latency",
                    "type": "SYSTEM_METRIC",
                    "property_id": "system_attribute:traces:latency",
                }
            )

        # Pre-registry clients remain supported only when neither identity
        # field is present.
        assert field.run_validation({"id": "config-id", "type": "EVAL"}) == {
            "id": "config-id",
            "type": "EVAL",
        }

    def test_property_registry_id_is_bound_to_saved_metric_family(self):
        from tracer.serializers.dashboard import (
            DashboardBreakdownSerializer,
            DashboardMetricSerializer,
        )

        valid_metric = DashboardMetricSerializer(
            data={
                "name": "model",
                "property_id": "system_attribute:traces:model",
                "type": "system_metric",
            }
        )
        assert valid_metric.is_valid(), valid_metric.errors

        template_metric = DashboardMetricSerializer(
            data={
                "name": "template-id",
                "property_id": "eval_template:template-id",
                "type": "eval_metric",
                "source": "all",
            }
        )
        assert template_metric.is_valid(), template_metric.errors

        config_metric = DashboardMetricSerializer(
            data={
                "name": "config-id",
                "property_id": "eval_config:config-id",
                "type": "eval_metric",
                "source": "traces",
            }
        )
        assert config_metric.is_valid(), config_metric.errors

        wrong_source = DashboardMetricSerializer(
            data={
                "name": "model",
                "property_id": "system_attribute:traces:model",
                "type": "system_metric",
                "source": "datasets",
            }
        )
        assert not wrong_source.is_valid()
        assert "property_id" in wrong_source.errors

        invalid_metric = DashboardMetricSerializer(
            data={
                "name": "model",
                "attribute_key": "model",
                "property_id": "custom_attribute:model",
                "type": "system_metric",
            }
        )
        assert not invalid_metric.is_valid()
        assert "property_id" in invalid_metric.errors

        annotation_breakdown = DashboardBreakdownSerializer(
            data={
                "name": "Quality",
                "label_id": "label-id",
                "property_id": "annotation:label-id",
                "type": "annotation_metric",
            }
        )
        assert annotation_breakdown.is_valid(), annotation_breakdown.errors

    def test_metrics_cache_separates_attribute_and_finite_catalogs(self):
        from tracer.services.dashboard_metrics_catalog import (
            get_cached_metrics_catalog,
        )

        workspace = SimpleNamespace(id="workspace-a")
        observed_keys = []

        def cached_empty_catalog(cache_key):
            observed_keys.append(cache_key)
            return []

        with patch(
            "tracer.services.dashboard_metrics_catalog.cache.get",
            side_effect=cached_empty_catalog,
        ):
            get_cached_metrics_catalog(workspace, include_custom_attributes=True)
            get_cached_metrics_catalog(workspace, include_custom_attributes=False)

        assert len(observed_keys) == 2
        assert observed_keys[0] != observed_keys[1]
        assert ":1::" in observed_keys[0]
        assert ":0::" in observed_keys[1]

    @pytest.mark.django_db
    def test_metrics_without_project_ids_returns_all(self, auth_client):
        """Unified metrics endpoint returns all metrics even without project_ids."""
        response = auth_client.get("/tracer/dashboard/metrics/")
        assert response.status_code == 200
        data = response.json()["result"]
        assert "metrics" in data

    @pytest.mark.django_db
    def test_metrics_endpoint_survives_cache_backend_outage(
        self, auth_client, observe_project
    ):
        """Prod django-redis has no ``IGNORE_EXCEPTIONS``, so a cache-backend
        outage used to re-raise into the view's ``except`` and 500 the
        metrics endpoint. The cache is best-effort — a get/set failure must
        fall through to ``build_metrics_catalog`` and return live results.
        """
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.cache.get",
                side_effect=RuntimeError("redis down"),
            ),
            patch(
                "tracer.services.dashboard_metrics_catalog.cache.set",
                side_effect=RuntimeError("redis down"),
            ),
            patch(
                "tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService"
            ) as analytics_cls,
        ):
            analytics_cls.return_value.get_span_attribute_keys_ch_for_projects.return_value = []
            response = auth_client.get(
                f"/tracer/dashboard/metrics/?project_ids={observe_project.id}"
            )
        assert response.status_code == 200
        metric_names = [m["name"] for m in response.json()["result"]["metrics"]]
        assert "latency" in metric_names

    @pytest.mark.django_db
    @patch("tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService")
    def test_metrics_returns_system_metrics(
        self, mock_analytics_cls, auth_client, observe_project
    ):
        mock_analytics_cls.return_value.get_span_attribute_keys_ch_for_projects.return_value = []
        response = auth_client.get(
            f"/tracer/dashboard/metrics/?project_ids={observe_project.id}"
        )
        assert response.status_code == 200
        data = response.json()["result"]
        # Unified API returns flat {"metrics": [...]} array
        assert "metrics" in data
        metric_names = [m["name"] for m in data["metrics"]]
        assert "latency" in metric_names
        assert "cost" in metric_names
        # latency_ms ("Duration") was removed from the catalog (duplicate of latency)
        assert "latency_ms" not in metric_names

    @pytest.mark.django_db
    @patch("tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService")
    def test_metrics_can_exclude_capped_attributes_without_losing_finite_catalog(
        self,
        mock_analytics_cls,
        auth_client,
        organization,
        workspace,
        observe_project,
        custom_eval_config,
        _annotation_label_factory,
    ):
        from model_hub.models.choices import (
            DataTypeChoices,
            SourceChoices,
            StatusType,
        )
        from model_hub.models.develop_dataset import Column, Dataset

        custom_eval_config.project = observe_project
        custom_eval_config.save(update_fields=["project"])
        annotation_label = _annotation_label_factory("Retained Annotation")
        dataset = Dataset.objects.create(
            name="Retained Dataset",
            organization=organization,
            workspace=workspace,
        )
        column = Column.objects.create(
            name="Retained Dataset Number",
            data_type=DataTypeChoices.FLOAT.value,
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            dataset=dataset,
        )

        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.cache.get",
                return_value=None,
            ),
            patch("tracer.services.dashboard_metrics_catalog.cache.set"),
            patch(
                "tracer.services.dashboard_metrics_catalog.Project.objects.filter"
            ) as project_filter,
        ):
            response = auth_client.get(
                "/tracer/dashboard/metrics/",
                {
                    "exclude_custom_attributes": "true",
                    "page": 1,
                    "page_size": 200,
                },
            )

        assert response.status_code == 200
        metrics = response.json()["result"]["metrics"]
        metric_names = {metric["name"] for metric in metrics}
        categories = {metric["category"] for metric in metrics}
        assert "latency" in metric_names
        assert str(custom_eval_config.eval_template_id) in metric_names
        assert str(annotation_label.id) in metric_names
        assert str(column.id) in metric_names
        assert {
            "system_metric",
            "eval_metric",
            "annotation_metric",
            "custom_column",
        } <= categories
        assert "custom_attribute" not in categories
        project_filter.assert_not_called()
        mock_analytics_cls.return_value.get_span_attribute_keys_ch_for_projects.assert_not_called()

    @staticmethod
    def _fill_workspace_to_project_count(organization, workspace, total):
        existing = Project.no_workspace_objects.filter(
            workspace=workspace, organization_id=organization.id
        ).count()
        for index in range(total - existing):
            Project.objects.create(
                name=f"Attribute Cap Project {index}",
                organization=organization,
                workspace=workspace,
                model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                trace_type="observe",
            )

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "query",
        [
            {},
            {
                "category": "custom_attribute",
                "source": "traces",
                "page": 1,
                "page_size": 50,
            },
        ],
    )
    @patch("tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService")
    def test_metrics_skips_custom_attributes_above_attribute_project_cap(
        self,
        mock_analytics_cls,
        query,
        auth_client,
        organization,
        workspace,
        observe_project,
    ):
        from tracer.services.clickhouse.attribute_reads import (
            ATTRIBUTE_READ_MAX_PROJECTS,
        )

        self._fill_workspace_to_project_count(
            organization, workspace, ATTRIBUTE_READ_MAX_PROJECTS + 1
        )
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.cache.get",
                return_value=None,
            ),
            patch("tracer.services.dashboard_metrics_catalog.cache.set"),
        ):
            response = auth_client.get("/tracer/dashboard/metrics/", query)

        assert response.status_code == 200
        metrics = response.json()["result"]["metrics"]
        if not query:
            assert "latency" in {metric["name"] for metric in metrics}
        assert all(metric["category"] != "custom_attribute" for metric in metrics)
        analytics = mock_analytics_cls.return_value
        analytics.get_span_attribute_keys_ch_for_projects.assert_not_called()

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "query",
        [
            {},
            {
                "category": "custom_attribute",
                "source": "traces",
                "page": 1,
                "page_size": 50,
            },
        ],
    )
    @patch("tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService")
    def test_metrics_reads_custom_attributes_at_attribute_project_cap(
        self,
        mock_analytics_cls,
        query,
        auth_client,
        organization,
        workspace,
        observe_project,
    ):
        from tracer.services.clickhouse.attribute_reads import (
            ATTRIBUTE_READ_MAX_PROJECTS,
        )

        self._fill_workspace_to_project_count(
            organization, workspace, ATTRIBUTE_READ_MAX_PROJECTS
        )
        analytics = mock_analytics_cls.return_value
        analytics.get_span_attribute_keys_ch_for_projects.return_value = [
            {"key": "freeform.attr", "type": "string"},
        ]
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.cache.get",
                return_value=None,
            ),
            patch("tracer.services.dashboard_metrics_catalog.cache.set"),
        ):
            response = auth_client.get("/tracer/dashboard/metrics/", query)

        assert response.status_code == 200
        metric_names = {
            metric["name"] for metric in response.json()["result"]["metrics"]
        }
        assert "freeform.attr" in metric_names
        analytics.get_span_attribute_keys_ch_for_projects.assert_called_once()
        scoped_projects = (
            analytics.get_span_attribute_keys_ch_for_projects.call_args.args[0]
        )
        assert len(set(scoped_projects)) == ATTRIBUTE_READ_MAX_PROJECTS

    @pytest.mark.django_db
    def test_metrics_keeps_configured_evals_when_direct_usage_read_times_out(
        self,
        auth_client,
        observe_project,
        custom_eval_config,
    ):
        custom_eval_config.project = observe_project
        custom_eval_config.save(update_fields=["project"])
        analytics = MagicMock()
        analytics.get_span_attribute_keys_ch_for_projects.return_value = []
        analytics.get_eval_config_ids_for_candidates_ch.side_effect = RuntimeError(
            "private ClickHouse timeout detail"
        )

        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.cache.get",
                return_value=None,
            ),
            patch("tracer.services.dashboard_metrics_catalog.cache.set"),
            patch(
                "tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService",
                return_value=analytics,
            ),
            patch(
                "tracer.services.dashboard_metrics_catalog.logger.warning"
            ) as warning,
        ):
            response = auth_client.get(
                f"/tracer/dashboard/metrics/?project_ids={observe_project.id}"
            )

        assert response.status_code == 200
        metric_names = {item["name"] for item in response.json()["result"]["metrics"]}
        assert str(custom_eval_config.eval_template_id) in metric_names
        assert "private ClickHouse timeout detail" not in str(response.json())
        assert any(
            call.args
            and call.args[0] == "dashboard_metrics_catalog_optimization_fallback"
            and call.kwargs.get("optimization") == "eval_usage"
            and call.kwargs.get("fallback") == "configured_eval_definitions"
            for call in warning.call_args_list
        )

    @pytest.mark.django_db
    def test_metrics_returns_agent_scoped_simulation_eval_metrics(
        self, auth_client, organization, workspace
    ):
        from model_hub.models.evals_metric import EvalTemplate
        from simulate.models import AgentDefinition
        from simulate.models.eval_config import SimulateEvalConfig
        from simulate.models.run_test import RunTest

        agent = AgentDefinition.objects.create(
            agent_name="Metrics Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+1234567001",
            inbound=True,
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        run_test = RunTest.objects.create(
            name="Metrics Test",
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
        )
        template = EvalTemplate.objects.create(
            name="Metrics Eval",
            organization=organization,
            workspace=workspace,
            config={"output": "pass_fail"},
        )
        eval_config = SimulateEvalConfig.objects.create(
            name="Metrics Eval Config",
            eval_template=template,
            run_test=run_test,
        )

        response = auth_client.get(
            f"/tracer/dashboard/metrics/?agent_definition_id={agent.id}"
        )

        assert response.status_code == 200
        metric = next(
            m
            for m in response.json()["result"]["metrics"]
            if m["name"] == str(eval_config.id)
        )
        assert metric["display_name"] == "Metrics Eval Config"
        assert metric["category"] == "eval_metric"
        assert metric["source"] == "simulation"
        assert metric["output_type"] == "PASS_FAIL"
        assert metric["choices"] == ["Passed", "Failed"]

    @pytest.mark.integration
    @pytest.mark.django_db
    def test_metrics_includes_span_backed_annotation_labels(
        self, auth_client, project, observation_span, user, organization, workspace
    ):
        from model_hub.models.choices import AnnotationTypeChoices
        from model_hub.models.develop_annotations import AnnotationsLabels
        from model_hub.models.score import Score

        label = AnnotationsLabels.objects.create(
            name="Quality",
            type=AnnotationTypeChoices.NUMERIC.value,
            organization=organization,
            workspace=workspace,
            project=project,
            settings={
                "min": 0,
                "max": 10,
                "step_size": 1,
                "display_type": "slider",
            },
        )
        Score.objects.create(
            source_type="observation_span",
            observation_span=observation_span,
            label=label,
            annotator=user,
            value={"value": 7},
            score_source="human",
            organization=organization,
            workspace=workspace,
        )

        response = _get_metrics_with_annotation_labels(
            auth_client,
            project.id,
            [label.id],
        )

        assert response.status_code == 200
        metric_names = [m["name"] for m in response.json()["result"]["metrics"]]
        assert str(label.id) in metric_names

    @pytest.mark.django_db
    def test_metrics_includes_configured_project_annotation_before_first_score(
        self,
        auth_client,
        project,
        organization,
        workspace,
    ):
        from model_hub.models.choices import AnnotationTypeChoices
        from model_hub.models.develop_annotations import AnnotationsLabels

        label = AnnotationsLabels.objects.create(
            name="Ready Before First Score",
            type=AnnotationTypeChoices.CATEGORICAL.value,
            organization=organization,
            workspace=workspace,
            project=project,
            settings={
                "options": [
                    {"value": "ready", "label": "Ready"},
                    {"value": "blocked", "label": "Blocked"},
                ],
                "strategy": None,
                "auto_annotate": False,
                "multi_choice": False,
                "rule_prompt": "",
            },
        )

        response = _get_metrics_with_annotation_labels(
            auth_client,
            project.id,
            [],
        )

        assert response.status_code == 200
        metric = next(
            entry
            for entry in response.json()["result"]["metrics"]
            if entry["name"] == str(label.id)
        )
        assert metric["category"] == "annotation_metric"
        assert metric["choice_options"] == [
            {"value": "ready", "label": "Ready"},
            {"value": "blocked", "label": "Blocked"},
        ]

    @pytest.mark.django_db
    @patch("tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService")
    def test_metrics_suppresses_customer_attribute_aliases_when_canonical_metric_exists(
        self,
        mock_analytics_cls,
        auth_client,
        observe_project,
    ):
        mock_analytics_cls.return_value.get_span_attribute_keys_ch_for_projects.return_value = [
            {"key": "call.bot_wpm", "type": "string"},
            {"key": "call.user_wpm", "type": "string"},
            {"key": "freeform.attr", "type": "string"},
        ]

        response = auth_client.get(
            f"/tracer/dashboard/metrics/?project_ids={observe_project.id}"
        )

        assert response.status_code == 200
        metrics = response.json()["result"]["metrics"]
        metric_names = [m["name"] for m in metrics]
        assert "bot_wpm" in metric_names
        assert "user_wpm" in metric_names
        assert "call.bot_wpm" not in metric_names
        assert "call.user_wpm" not in metric_names
        assert "freeform.attr" in metric_names

    @pytest.mark.django_db
    @patch("tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService")
    def test_metrics_exposes_agent_talk_percentage_for_simulator_project(
        self,
        mock_analytics_cls,
        auth_client,
        organization,
        workspace,
    ):
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project, ProjectSourceChoices

        simulator_project = Project.objects.create(
            name="Voice Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            source=ProjectSourceChoices.SIMULATOR.value,
        )
        mock_analytics_cls.return_value.get_span_attribute_keys_ch_for_projects.return_value = [
            {"key": "call.talk_ratio", "type": "number"},
            {"key": "freeform.attr", "type": "string"},
        ]

        response = auth_client.get(
            f"/tracer/dashboard/metrics/?project_ids={simulator_project.id}"
        )

        assert response.status_code == 200
        metrics = response.json()["result"]["metrics"]
        metric_names = [m["name"] for m in metrics]
        assert "agent_talk_percentage" in metric_names
        # Raw call.talk_ratio collapsed by _suppress_customer_attribute_metric_aliases
        # once the canonical agent_talk_percentage is published.
        assert "call.talk_ratio" not in metric_names
        assert "freeform.attr" in metric_names

        entry = next(m for m in metrics if m["name"] == "agent_talk_percentage")
        assert entry["category"] == "system_metric"
        assert entry["source"] == "traces"
        assert entry["type"] == "number"

    @pytest.mark.django_db
    @patch("tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService")
    def test_metrics_hides_agent_talk_percentage_for_non_simulator_project(
        self,
        mock_analytics_cls,
        auth_client,
        observe_project,
    ):
        # observe_project defaults to ProjectSourceChoices.PROTOTYPE.
        mock_analytics_cls.return_value.get_span_attribute_keys_ch_for_projects.return_value = [
            {"key": "call.talk_ratio", "type": "number"}
        ]

        response = auth_client.get(
            f"/tracer/dashboard/metrics/?project_ids={observe_project.id}"
        )

        assert response.status_code == 200
        metric_names = [m["name"] for m in response.json()["result"]["metrics"]]
        assert "agent_talk_percentage" not in metric_names

    @pytest.mark.django_db
    @patch("tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService")
    def test_metrics_hides_agent_talk_percentage_when_mixed_sources(
        self,
        mock_analytics_cls,
        auth_client,
        organization,
        workspace,
        observe_project,
    ):
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project, ProjectSourceChoices

        simulator_project = Project.objects.create(
            name="Voice Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            source=ProjectSourceChoices.SIMULATOR.value,
        )
        mock_analytics_cls.return_value.get_span_attribute_keys_ch_for_projects.return_value = []

        response = auth_client.get(
            "/tracer/dashboard/metrics/"
            f"?project_ids={simulator_project.id},{observe_project.id}"
        )

        assert response.status_code == 200
        metric_names = [m["name"] for m in response.json()["result"]["metrics"]]
        # Gate requires *every* queried project to be SIMULATOR — mixed scope
        # must hide the option so a non-voice project can't filter on it.
        assert "agent_talk_percentage" not in metric_names

    @pytest.mark.django_db
    def test_metrics_hides_agent_talk_percentage_without_explicit_project_ids(
        self, auth_client
    ):
        # Workspace-wide call (used by dashboard widget pickers) must not
        # expose the voice-only metric.
        response = auth_client.get("/tracer/dashboard/metrics/")
        assert response.status_code == 200
        metric_names = [m["name"] for m in response.json()["result"]["metrics"]]
        assert "agent_talk_percentage" not in metric_names

    @pytest.fixture
    def _annotation_label_factory(self, db, organization, workspace):
        from model_hub.models.choices import AnnotationTypeChoices
        from model_hub.models.develop_annotations import AnnotationsLabels

        def _make(name="Test Annotation Label"):
            return AnnotationsLabels.objects.create(
                name=name,
                type=AnnotationTypeChoices.NUMERIC.value,
                organization=organization,
                workspace=workspace,
                settings={
                    "min": 0,
                    "max": 10,
                    "step_size": 1,
                    "display_type": "slider",
                },
            )

        return _make

    @pytest.mark.django_db
    def test_metrics_returns_span_attached_annotation_label(
        self,
        auth_client,
        organization,
        observe_project,
        user,
        _annotation_label_factory,
    ):
        """Span-attached Score (trace=NULL) must surface its label in the metrics API."""
        from model_hub.models.score import Score
        from tracer.models.observation_span import ObservationSpan
        from tracer.models.trace import Trace

        trace = Trace.objects.create(project=observe_project, name="Span-Anno Trace")
        span = ObservationSpan.objects.create(
            id=f"span_{uuid.uuid4().hex[:16]}",
            project=observe_project,
            trace=trace,
            name="Span With Annotation",
            observation_type="llm",
        )
        label = _annotation_label_factory(name="Span Attached Label")
        Score.objects.create(
            source_type="observation_span",
            observation_span=span,
            label=label,
            annotator=user,
            value={"value": 5.0},
            score_source="human",
            organization=organization,
        )

        response = _get_metrics_with_annotation_labels(
            auth_client,
            observe_project.id,
            [label.id],
        )
        assert response.status_code == 200
        metrics = response.json()["result"]["metrics"]
        annotation_ids = [
            m["name"] for m in metrics if m.get("category") == "annotation_metric"
        ]
        assert str(label.id) in annotation_ids, (
            "Span-attached annotation label was not returned — regression of TH-4914"
        )

    @pytest.mark.django_db
    def test_metrics_returns_trace_attached_annotation_label(
        self,
        auth_client,
        organization,
        observe_project,
        user,
        _annotation_label_factory,
    ):
        """Trace-attached Score path keeps working alongside the span branch."""
        from model_hub.models.score import Score
        from tracer.models.trace import Trace

        trace = Trace.objects.create(
            project=observe_project,
            name="Trace For Annotation",
        )
        label = _annotation_label_factory(name="Trace Attached Label")
        Score.objects.create(
            source_type="trace",
            trace=trace,
            label=label,
            annotator=user,
            value={"value": 7.0},
            score_source="human",
            organization=organization,
        )

        response = _get_metrics_with_annotation_labels(
            auth_client,
            observe_project.id,
            [label.id],
        )
        assert response.status_code == 200
        metrics = response.json()["result"]["metrics"]
        annotation_ids = [
            m["name"] for m in metrics if m.get("category") == "annotation_metric"
        ]
        assert str(label.id) in annotation_ids

    @pytest.mark.django_db
    @patch("tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService")
    def test_metrics_excludes_annotation_label_from_other_project(
        self,
        mock_analytics_cls,
        auth_client,
        organization,
        workspace,
        observe_project,
        user,
        _annotation_label_factory,
    ):
        """A label used only in a different project must not leak into this one."""
        mock_analytics_cls.return_value.get_span_attribute_keys_ch_for_projects.return_value = []
        from model_hub.models.ai_model import AIModel
        from model_hub.models.score import Score
        from tracer.models.observation_span import ObservationSpan
        from tracer.models.project import Project
        from tracer.models.trace import Trace

        other_project = Project.objects.create(
            name="Other Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        other_trace = Trace.objects.create(project=other_project, name="Other Trace")
        other_span = ObservationSpan.objects.create(
            id=f"span_{uuid.uuid4().hex[:16]}",
            project=other_project,
            trace=other_trace,
            name="Other Span",
            observation_type="llm",
        )
        label = _annotation_label_factory(name="Other Project Label")
        Score.objects.create(
            source_type="observation_span",
            observation_span=other_span,
            label=label,
            annotator=user,
            value={"value": 1.0},
            score_source="human",
            organization=organization,
        )

        response = auth_client.get(
            f"/tracer/dashboard/metrics/?project_ids={observe_project.id}"
        )
        assert response.status_code == 200
        annotation_ids = [
            m["name"]
            for m in response.json()["result"]["metrics"]
            if m.get("category") == "annotation_metric"
        ]
        assert str(label.id) not in annotation_ids

    # ------------------------------------------------------------------
    # /filter_values endpoint — name / span_name col_map coverage.
    # The handler whitelists allowed system metric column ids; "name"
    # and "span_name" were missing so the FE picker showed empty
    # suggestions for Trace Name / Span Name filters.
    # ------------------------------------------------------------------

    @pytest.mark.parametrize("metric_name", ["name", "span_name", "service_name"])
    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_accepts_name_aliases(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        metric_name,
        auth_client,
        observe_project,
    ):
        mock_result = MagicMock()
        mock_result.data = [{"val": "agent.handle_request"}, {"val": "chain.run"}]
        mock_analytics_cls.return_value.execute_ch_query.return_value = mock_result

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            f"?metric_name={metric_name}"
            "&metric_type=system_metric"
            f"&project_ids={observe_project.id}"
            "&source=traces"
        )
        assert response.status_code == 200
        values = response.json()["result"]["values"]
        labels = [v["label"] for v in values]
        assert labels == ["agent.handle_request", "chain.run"]

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_name_restricts_to_root_spans(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """`metric_name=name` (Trace Name) must scope to root spans.

        CH25 v2 spans write '' (not NULL) on the non-nullable parent_span_id
        for root spans, so the clause must match both forms or it returns 0 rows.
        """
        mock_result = MagicMock()
        mock_result.data = []
        mock_analytics_cls.return_value.execute_ch_query.return_value = mock_result

        auth_client.get(
            "/tracer/dashboard/filter_values/"
            f"?metric_name=name&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        sql_arg = mock_analytics_cls.return_value.execute_ch_query.call_args[0][0]
        assert (
            "(latest_parent_span_id IS NULL OR latest_parent_span_id = '')" in sql_arg
        )
        assert "argMax(tuple(parent_span_id), _version).1" in sql_arg

    @pytest.mark.parametrize("metric_name", ["span_name", "service_name"])
    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_span_name_does_not_restrict_to_root(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        metric_name,
        auth_client,
        observe_project,
    ):
        """span_name / service_name should NOT add the root-span clause."""
        mock_result = MagicMock()
        mock_result.data = []
        mock_analytics_cls.return_value.execute_ch_query.return_value = mock_result

        auth_client.get(
            "/tracer/dashboard/filter_values/"
            f"?metric_name={metric_name}&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        sql_arg = mock_analytics_cls.return_value.execute_ch_query.call_args[0][0]
        assert "argMax(tuple(parent_span_id), _version).1" in sql_arg
        assert (
            "AND (latest_parent_span_id IS NULL OR latest_parent_span_id = '')"
            not in sql_arg
        )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_service_name_uses_service_name_col(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """service_name must select the real `service_name` column (OTel
        service.name) — the same column _STRING_FILTER_COL filters on — not the
        span `name`/`trace_name`, else the picker offers unmatchable values."""
        mock_result = MagicMock()
        mock_result.data = []
        mock_analytics_cls.return_value.execute_ch_query.return_value = mock_result

        auth_client.get(
            "/tracer/dashboard/filter_values/"
            f"?metric_name=service_name&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        sql_arg = mock_analytics_cls.return_value.execute_ch_query.call_args[0][0]
        assert "argMax(tuple(service_name), _version).1 AS raw_value" in sql_arg
        assert "argMax(tuple(name), _version).1 AS raw_value" not in sql_arg
        assert "trace_name" not in sql_arg

    # ------------------------------------------------------------------
    # /filter_values — span-scan time bounds.
    # `spans` is PARTITION BY toDate(start_time); without a start_time bound
    # these DISTINCT scans read the project's whole history (measured: 19M
    # rows / 51 GiB on the largest tenant, tripping the endpoint timeout).
    # ------------------------------------------------------------------

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_bounds_scan_by_default_lookback(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            ["checkout"]
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {"value": "checkout", "type": "string", "label": "checkout"}
        ]
        mock_selector_cls.return_value.read_values.assert_called_once_with(
            [str(observe_project.id)],
            "prompt_slug",
            search="",
            max_values=500,
        )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_honors_search(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """Search is passed as literal UTF-8 text with a tighter result cap."""
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            ["agent_100%_done"]
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
            "&search=100%25_d"  # url-encoded "100%_d" — % and _ are literals
        )

        assert response.status_code == 200
        mock_selector_cls.return_value.read_values.assert_called_once_with(
            [str(observe_project.id)],
            "prompt_slug",
            search="100%_d",
            max_values=20,
        )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_search_of_ngram_size_scans_unbounded(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """Long searches use the same bounded selector as every other search."""
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            ["gpt-4o-mini"]
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=model_name&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
            "&search=gpt-"
        )

        assert response.status_code == 200
        mock_selector_cls.return_value.read_values.assert_called_once_with(
            [str(observe_project.id)],
            "model_name",
            search="gpt-",
            max_values=20,
        )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_short_search_stays_windowed(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        mock_selector_cls.return_value.read_values.return_value = (
            _attribute_value_read()
        )

        auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=model_name&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
            "&search=gpt"
        )

        mock_selector_cls.return_value.read_values.assert_called_once_with(
            [str(observe_project.id)],
            "model_name",
            search="gpt",
            max_values=20,
        )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_search_companion_lowercases_needle(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """Case is preserved at the boundary; selector matching casefolds it."""
        mock_selector_cls.return_value.read_values.return_value = (
            _attribute_value_read()
        )

        auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
            "&search=AgEnT"
        )

        assert (
            mock_selector_cls.return_value.read_values.call_args.kwargs["search"]
            == "AgEnT"
        )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_span_scans_run_in_break_mode(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """The endpoint uses the selector's throw-and-sanitize policy."""
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            ["checkout"]
        )

        auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        mock_selector_cls.return_value.read_values.assert_called_once()

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_empty_window_stays_a_single_bounded_call(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        mock_selector_cls.return_value.read_values.return_value = (
            _attribute_value_read()
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == []
        mock_selector_cls.return_value.read_values.assert_called_once()

    @pytest.mark.parametrize(
        "values",
        [
            (),
            ("partial-value",),
        ],
        ids=["empty-budget", "partial-budget"],
    )
    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_incomplete_read_is_sanitized_503(
        self,
        mock_selector_cls,
        values,
        auth_client,
        observe_project,
    ):
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            values,
            complete=False,
            error_code="read_budget_exceeded",
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 503
        payload = json.dumps(response.json())
        assert "temporarily unavailable" in payload
        assert response.json()["code"] == "service_unavailable"
        assert "partial-value" not in payload
        assert "read_budget_exceeded" not in payload

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_empty_cap_is_labelled_sample(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            (),
            complete=False,
            error_code="sample_limit",
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=absent_heavy_key&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 200
        assert response.json()["result"] == {
            "values": [],
            "query_complete": False,
            "query_status": "sampled",
            "query_error_code": "sample_limit",
            "query_window_start": "2025-08-01T00:00:00Z",
            "query_window_end": "2026-08-01T00:00:00Z",
        }

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_nonempty_cap_is_labelled_sample(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            ("verified-value",),
            complete=False,
            error_code="sample_limit",
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 200
        payload = response.json()["result"]
        assert payload["values"] == [
            {
                "value": "verified-value",
                "type": "string",
                "label": "verified-value",
            }
        ]
        assert payload["query_complete"] is False
        assert payload["query_status"] == "sampled"
        assert payload["query_error_code"] == "sample_limit"

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_cursor_pages_are_opaque_and_unique(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        now = datetime(2026, 8, 1, tzinfo=UTC)
        completed_digest = attribute_value_cursor_digest("string", "completed")
        failed_digest = attribute_value_cursor_digest("string", "failed")
        queued_digest = attribute_value_cursor_digest("string", "queued")
        first_before = (
            str(observe_project.id),
            "trace-first",
            "span-first",
            now - timedelta(minutes=1),
        )
        selector = mock_selector_cls.return_value
        retained_start = now - timedelta(days=400)
        selector.retained_window_start.return_value = retained_start
        selector.read_value_cursor_page.side_effect = [
            _attribute_value_cursor_page(
                ("completed", "failed"),
                has_more=True,
                next_before_identity=first_before,
                seen_value_digests=(completed_digest, failed_digest),
                next_segment_start=now - timedelta(minutes=5),
            ),
            _attribute_value_cursor_page(
                ("queued",),
                has_more=False,
                seen_value_digests=(
                    completed_digest,
                    failed_digest,
                    queued_digest,
                ),
            ),
        ]

        first = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "metric_name": "call.status",
                "metric_type": "custom_attribute",
                "project_ids": str(observe_project.id),
                "source": "traces",
                "page_size": 2,
                "attribute_type": "string",
            },
        )

        assert first.status_code == 200
        first_payload = first.json()["result"]
        assert [value["value"] for value in first_payload["values"]] == [
            "completed",
            "failed",
        ]
        assert first_payload["has_more"] is True
        assert first_payload["browse_status"] == "continuation"
        assert isinstance(first_payload["next_cursor"], str)
        assert first_payload["attribute_type"] == "string"
        assert first_payload["query_complete"] is True
        assert first_payload["query_status"] == "complete"
        assert "query_error_code" not in first_payload
        # The optional retained-window lookup runs on its own bounded selector;
        # the page selector is built afterwards from the remaining wall.
        lookup_init, selector_init = (
            call.kwargs for call in mock_selector_cls.call_args_list[:2]
        )
        assert set(lookup_init) == {
            "typed_only",
            "json_attribute_mode",
            "wall_timeout_ms",
            "retained_lookup_deadline",
        }
        assert (
            lookup_init["retained_lookup_deadline"].total_ms
            <= ATTRIBUTE_READ_METADATA_TIMEOUT_MS
        )
        # The page selector also takes the request's organization, which the
        # recording gate of its URL values decides in.
        assert set(selector_init) == {
            "typed_only",
            "organization",
            "json_attribute_mode",
            "wall_timeout_ms",
        }
        assert selector_init["typed_only"] is True
        assert selector_init["json_attribute_mode"] == "arrays"
        # Project authorization and cursor setup consume the same request-owned
        # wall. The selector therefore receives the positive *remaining*
        # budget rather than starting a new independent timeout.
        assert (
            0
            < selector_init["wall_timeout_ms"]
            <= ATTRIBUTE_PROPERTY_PICKER_WALL_TIMEOUT_MS
        )
        first_kwargs = selector.read_value_cursor_page.call_args_list[0].kwargs
        assert first_kwargs["window_start"] == retained_start
        assert first_kwargs["continue_operation"] is True
        frozen_window_end = first_kwargs["window_end"]

        second = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "metric_name": "call.status",
                "metric_type": "custom_attribute",
                "project_ids": str(observe_project.id),
                "source": "traces",
                "page_size": 2,
                "attribute_type": "string",
                "cursor": first_payload["next_cursor"],
            },
        )

        assert second.status_code == 200
        second_payload = second.json()["result"]
        assert [value["value"] for value in second_payload["values"]] == ["queued"]
        assert second_payload["has_more"] is False
        assert second_payload["browse_status"] == "exhausted"
        assert second_payload["next_cursor"] is None
        assert selector.read_value_cursor_page.call_count == 2
        second_kwargs = selector.read_value_cursor_page.call_args_list[1].kwargs
        assert second_kwargs["window_start"] == retained_start
        assert second_kwargs["continue_operation"] is False
        assert second_kwargs["window_end"] == frozen_window_end
        assert second_kwargs["before_identity"] == first_before
        assert second_kwargs["segment_start"] == now - timedelta(minutes=5)
        assert second_kwargs["attribute_type"] == "string"
        assert second_kwargs["seen_value_digests"] == (
            completed_digest,
            failed_digest,
        )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_signed_cursor_roundtrips_after_tracking_prefix_is_full(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        now = datetime(2026, 8, 1, tzinfo=UTC)
        seen = tuple(
            attribute_value_cursor_digest("string", f"prior-{index}")
            for index in range(ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS)
        )
        first_before = (
            str(observe_project.id),
            "trace-at-cap",
            "span-at-cap",
            now - timedelta(minutes=1),
        )
        second_before = (
            str(observe_project.id),
            "trace-after-cap",
            "span-after-cap",
            now - timedelta(minutes=2),
        )
        selector = mock_selector_cls.return_value
        selector.retained_window_start.return_value = now - timedelta(days=365)
        selector.read_value_cursor_page.side_effect = [
            _attribute_value_cursor_page(
                ("prior-4095",),
                has_more=True,
                next_before_identity=first_before,
                seen_value_digests=seen,
            ),
            _attribute_value_cursor_page(
                ("after-cap",),
                has_more=True,
                next_before_identity=second_before,
                seen_value_digests=seen,
            ),
            _attribute_value_cursor_page(
                (),
                has_more=False,
                seen_value_digests=seen,
            ),
        ]
        params = {
            "metric_name": "call.status",
            "metric_type": "custom_attribute",
            "project_ids": str(observe_project.id),
            "source": "traces",
            "page_size": 1,
            "attribute_type": "string",
        }

        first = auth_client.get("/tracer/dashboard/filter_values/", params)
        first_payload = first.json()["result"]
        second = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {**params, "cursor": first_payload["next_cursor"]},
        )
        second_payload = second.json()["result"]
        third = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {**params, "cursor": second_payload["next_cursor"]},
        )
        third_payload = third.json()["result"]

        assert first.status_code == second.status_code == third.status_code == 200
        assert second_payload["values"][0]["value"] == "after-cap"
        assert second_payload["browse_status"] == "continuation"
        assert second_payload["next_cursor"]
        assert second_payload["next_cursor"] != first_payload["next_cursor"]
        assert third_payload["values"] == []
        assert third_payload["browse_status"] == "exhausted"
        assert third_payload["next_cursor"] is None
        assert selector.read_value_cursor_page.call_count == 3
        assert (
            selector.read_value_cursor_page.call_args_list[1].kwargs[
                "seen_value_digests"
            ]
            == seen
        )
        assert (
            selector.read_value_cursor_page.call_args_list[1].kwargs["before_identity"]
            == first_before
        )
        assert (
            selector.read_value_cursor_page.call_args_list[2].kwargs[
                "seen_value_digests"
            ]
            == seen
        )
        assert (
            selector.read_value_cursor_page.call_args_list[2].kwargs["before_identity"]
            == second_before
        )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_rejects_scan_slice_that_mismatches_order(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        now = datetime(2026, 8, 1, tzinfo=UTC)
        digest = attribute_value_cursor_digest("string", "Rechazado")
        selector = mock_selector_cls.return_value
        selector.retained_window_start.return_value = now - timedelta(days=365)
        selector.read_value_cursor_page.return_value = _attribute_value_cursor_page(
            ("Rechazado",),
            has_more=True,
            next_before_identity=(
                str(observe_project.id),
                "trace-rechazado",
                "span-rechazado",
                now - timedelta(minutes=1),
            ),
            seen_value_digests=(digest,),
            next_segment_start=now - timedelta(minutes=5),
        )
        params = {
            "metric_name": "final_status",
            "metric_type": "custom_attribute",
            "project_ids": str(observe_project.id),
            "source": "traces",
            "page_size": 10,
            "search": "Rechazado",
        }
        first = auth_client.get("/tracer/dashboard/filter_values/", params)
        assert first.status_code == 200
        token = first.json()["result"]["next_cursor"]
        payload = signing.loads(
            token,
            key=settings.SECRET_KEY,
            salt=CURSOR_SALT,
        )
        payload["scan_slice_end"] = {
            "$datetime": (now - timedelta(seconds=1)).isoformat()
        }
        malformed = signing.dumps(
            payload,
            key=settings.SECRET_KEY,
            salt=CURSOR_SALT,
            compress=True,
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {**params, "cursor": malformed},
        )

        assert response.status_code == 400
        assert response.json()["code"] == "invalid_cursor"
        assert selector.read_value_cursor_page.call_count == 1

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_exposes_truthful_browse_limit(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        selector = mock_selector_cls.return_value
        selector.retained_window_start.return_value = datetime(2025, 8, 1, tzinfo=UTC)
        selector.read_value_cursor_page.return_value = _attribute_value_cursor_page(
            (),
            has_more=False,
            browse_status="limit_reached",
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "metric_name": "call.status",
                "metric_type": "custom_attribute",
                "project_ids": str(observe_project.id),
                "source": "traces",
                "page_size": 10,
            },
        )

        assert response.status_code == 200
        payload = response.json()["result"]
        assert payload["values"] == []
        assert payload["has_more"] is False
        assert payload["next_cursor"] is None
        assert payload["browse_status"] == "limit_reached"

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_cursor_is_bound_to_search_and_rejects_mismatch(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        now = datetime(2026, 8, 1, tzinfo=UTC)
        digest = attribute_value_cursor_digest("string", "completed")
        selector = mock_selector_cls.return_value
        selector.retained_window_start.return_value = now - timedelta(days=365)
        selector.read_value_cursor_page.return_value = _attribute_value_cursor_page(
            ("completed",),
            has_more=True,
            next_before_identity=(
                str(observe_project.id),
                "trace-first",
                "span-first",
                now - timedelta(minutes=1),
            ),
            seen_value_digests=(digest,),
        )
        base = {
            "metric_name": "call.status",
            "metric_type": "custom_attribute",
            "project_ids": str(observe_project.id),
            "source": "traces",
            "page_size": 10,
        }
        first = auth_client.get("/tracer/dashboard/filter_values/", base)
        token = first.json()["result"]["next_cursor"]

        mismatched = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {**base, "search": "failed", "cursor": token},
        )

        assert mismatched.status_code == 400
        assert mismatched.json()["code"] == "cursor_mismatch"
        assert selector.read_value_cursor_page.call_count == 1

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_rejects_malformed_cursor_without_clickhouse(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        response = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "metric_name": "call.status",
                "metric_type": "custom_attribute",
                "project_ids": str(observe_project.id),
                "source": "traces",
                "page_size": 10,
                "cursor": "not-a-signed-cursor",
            },
        )

        assert response.status_code == 400
        assert response.json()["code"] == "invalid_cursor"
        mock_selector_cls.return_value.read_value_cursor_page.assert_not_called()

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_legacy_request_does_not_enter_cursor_mode(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            ("completed",)
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=call.status&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 200
        mock_selector_cls.return_value.read_values.assert_called_once()
        mock_selector_cls.return_value.read_value_cursor_page.assert_not_called()

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_preserves_json_array_type(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            ("Rechazado",), attribute_type="array"
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=final_status&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {
                "value": "Rechazado",
                "type": "array",
                "label": "Rechazado",
            }
        ]

    def test_filter_values_response_serializer_accepts_legacy_options_without_type(
        self,
    ):
        serializer = DashboardFilterValuesResponseSerializer(
            data={
                "status": True,
                "result": {
                    "values": [{"value": "legacy", "label": "legacy"}],
                },
            }
        )

        assert serializer.is_valid(), serializer.errors

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_query_defect_returns_sanitized_500(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """Query defects are server failures, never an empty picker or raw SQL."""
        mock_selector_cls.return_value.read_values.side_effect = ServerException(
            "private ClickHouse query detail", code=47
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 500
        payload = json.dumps(response.json())
        assert "could not be loaded" in payload
        assert response.json()["code"] == "server_error"
        assert "private ClickHouse" not in payload

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_programming_error_returns_sanitized_500(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """Programming defects are sanitized server errors, not bad requests."""
        mock_selector_cls.return_value.read_values.side_effect = RuntimeError(
            "private attribute compiler invariant"
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 500
        payload = json.dumps(response.json())
        assert "could not be loaded" in payload
        assert response.json()["code"] == "server_error"
        assert "compiler invariant" not in payload

    @pytest.mark.parametrize("code", [241, 386], ids=["memory", "heterogeneous"])
    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_custom_attribute_resource_failure_is_sanitized_503(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        code,
        auth_client,
        observe_project,
    ):
        mock_selector_cls.return_value.read_values.side_effect = ServerException(
            "private attribute memory failure and SQL",
            code=code,
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 503
        payload = json.dumps(response.json())
        assert "temporarily unavailable" in payload
        assert response.json()["code"] == "service_unavailable"
        assert "private attribute" not in payload

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_serializer_validation_remains_sanitized_400(
        self,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        response = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "metric_name": "prompt_slug",
                "metric_type": "custom_attribute",
                "project_ids": str(observe_project.id),
                "source": "traces",
                "search": "x" * 513,
            },
        )

        assert response.status_code == 400
        assert "search" in json.dumps(response.json()).lower()
        assert "traceback" not in json.dumps(response.json()).lower()
        mock_selector_cls.assert_not_called()

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.AttributeReadSelector")
    def test_filter_values_ignores_caller_supplied_window(
        self,
        mock_selector_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """A caller-sent range does not override selector-owned windows."""
        mock_selector_cls.return_value.read_values.return_value = _attribute_value_read(
            ["checkout"]
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=prompt_slug&metric_type=custom_attribute"
            f"&project_ids={observe_project.id}&source=traces"
            "&start_time=2020-01-01T00:00:00Z&end_time=2030-01-01T00:00:00Z"
        )

        assert response.status_code == 200
        kwargs = mock_selector_cls.return_value.read_values.call_args.kwargs
        assert "window_start" not in kwargs
        assert "window_end" not in kwargs

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_system_metric_bounds_scan(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        mock_result = MagicMock()
        mock_result.data = [{"val": "gpt-4o"}]
        mock_analytics_cls.return_value.execute_ch_query.return_value = mock_result

        auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=model&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        call = mock_analytics_cls.return_value.execute_ch_query.call_args
        sql_arg, params = call.args[:2]
        assert "start_time >= %(window_start)s" in sql_arg
        assert "start_time < %(window_end)s" in sql_arg
        assert params["window_end"] - params["window_start"] == timedelta(days=7)
        assert "argMax(is_deleted, _version) AS latest_is_deleted" in sql_arg
        assert "WHERE latest_is_deleted = 0" in sql_arg
        assert call.kwargs["settings"]["timeout_overflow_mode"] == "throw"
        assert call.kwargs["settings"]["read_overflow_mode"] == "throw"

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AttributeReadSelector")
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_system_metric_cursor_uses_retained_window_without_sampling(
        self,
        mock_analytics_cls,
        mock_selector_cls,
        auth_client,
        observe_project,
    ):
        retained_start = datetime(2024, 1, 1, tzinfo=UTC)
        mock_selector_cls.return_value.retained_window_start.return_value = (
            retained_start
        )
        mock_analytics_cls.return_value.execute_ch_query.return_value = MagicMock(
            data=[{"val": "gpt-4o"}, {"val": "gpt-5"}]
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "metric_name": "model",
                "metric_type": "system_metric",
                "project_ids": str(observe_project.id),
                "source": "traces",
                "page_size": 1,
            },
        )

        assert response.status_code == 200
        payload = response.json()["result"]
        assert payload["values"] == [{"value": "gpt-4o", "label": "gpt-4o"}]
        assert payload["query_complete"] is True
        assert payload["query_status"] == "complete"
        assert payload["has_more"] is True
        assert payload["browse_status"] == "continuation"
        assert isinstance(payload["next_cursor"], str)
        assert payload["query_window_start"] == "2024-01-01T00:00:00+00:00"
        calls = mock_analytics_cls.return_value.execute_ch_query.call_args_list
        # The page's own read; the listed values' counts are read after it.
        call = next(c for c in calls if "LIMIT %(result_limit)s" in c.args[0])
        assert (
            call.args[1]["window_end"] - call.args[1]["window_start"]
            == FILTER_VALUE_CURSOR_INITIAL_SEGMENT
        )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_system_metric_roundtrips_radix_state_past_4096(
        self,
        mock_analytics_cls,
        auth_client,
        observe_project,
    ):
        scope = {"test_principal": "system-radix-roundtrip"}
        page_size = 1
        window_end = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
        window_start = window_end - timedelta(minutes=5)
        cursor_query = {
            "metric_name": "status",
            "metric_type": "system_metric",
            "source": "traces",
            "project_ids": [str(observe_project.id)],
            "search": "",
        }
        state_binding = {
            "scope": scope,
            "query": cursor_query,
            "page_size": page_size,
            "window_start": window_start,
            "window_end": window_end,
        }
        legacy_digests = (
            _value_digest("completed"),
            *(
                hashlib.md5(  # noqa: S324 - deterministic non-security test digest
                    f"legacy-system-{index}".encode(),
                    usedforsecurity=False,
                ).hexdigest()
                for index in range(ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS)
            ),
        )
        seen_reference = persist_attribute_cursor_seen_state(
            AttributeCursorSeenState((), None),
            legacy_digests,
            resource="dashboard_system_filter_values",
            binding=state_binding,
            validate_digest=lambda value: (
                len(value) == 32 and all(char in "0123456789abcdef" for char in value)
            ),
        )
        cursor = encode_list_cursor(
            resource="dashboard_system_filter_values",
            scope=scope,
            query=cursor_query,
            page_size=page_size,
            window_start=window_start,
            window_end=window_end,
            order=(window_end, window_start, "", seen_reference),
            seen_rows=ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS + 1,
        )
        mock_analytics_cls.return_value.execute_ch_query.return_value = MagicMock(
            data=[{"val": "completed"}, {"val": "new-status"}]
        )

        with patch(
            "tracer.views.dashboard.cursor_scope_for_request",
            return_value=scope,
        ):
            response = auth_client.get(
                "/tracer/dashboard/filter_values/",
                {
                    "metric_name": "status",
                    "metric_type": "system_metric",
                    "project_ids": str(observe_project.id),
                    "source": "traces",
                    "page_size": page_size,
                    "cursor": cursor,
                },
            )

        assert response.status_code == 200
        payload = response.json()["result"]
        assert payload["values"] == [{"value": "new-status", "label": "new-status"}]
        assert payload["has_more"] is True
        continued = decode_list_cursor(
            payload["next_cursor"],
            resource="dashboard_system_filter_values",
            scope=scope,
            query=cursor_query,
            page_size=page_size,
        )
        assert continued.seen_rows == ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS + 2
        continued_state = load_attribute_cursor_seen_state(
            continued.order[3],
            resource="dashboard_system_filter_values",
            binding=state_binding,
            validate_digest=lambda value: (
                len(value) == 32 and all(char in "0123456789abcdef" for char in value)
            ),
        )
        assert continued_state.seen_count == ATTRIBUTE_CURSOR_STATE_MAX_DIGESTS + 2
        assert continued_state.contains(_value_digest("completed")) is True
        assert continued_state.contains(_value_digest("new-status")) is True

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "metric_name,source",
        [
            ("user_id", "traces"),
            ("user_id", "sessions"),
            ("user_id_type", "sessions"),
            ("user_id_hash", "sessions"),
        ],
    )
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_end_user_cursor_reaches_values_after_first_page(
        self,
        mock_analytics_cls,
        auth_client,
        observe_project,
        metric_name,
        source,
    ):
        analytics = mock_analytics_cls.return_value
        analytics.execute_ch_query.side_effect = [
            MagicMock(data=[{"val": "alice"}, {"val": "bob"}]),
            MagicMock(data=[{"val": "bob"}]),
        ]
        params = {
            "metric_name": metric_name,
            "metric_type": "system_metric",
            "project_ids": str(observe_project.id),
            "source": source,
            "page_size": 1,
        }
        if source == "sessions":
            params["property_id"] = (
                f"system_attribute:users:{'user' if metric_name == 'user_id' else metric_name}"
            )

        first = auth_client.get("/tracer/dashboard/filter_values/", params)
        first_payload = first.json()["result"]
        second = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {**params, "cursor": first_payload["next_cursor"]},
        )

        assert first.status_code == second.status_code == 200
        assert first_payload["values"] == [{"value": "alice", "label": "alice"}]
        assert first_payload["has_more"] is True
        assert second.json()["result"]["values"] == [{"value": "bob", "label": "bob"}]
        assert second.json()["result"]["has_more"] is False
        first_sql = analytics.execute_ch_query.call_args_list[0].args[0]
        second_params = analytics.execute_ch_query.call_args_list[1].args[1]
        assert "FROM end_users" in first_sql
        assert f"argMax(tuple({metric_name}), version).1 AS raw_value" in first_sql
        assert "FINAL" not in first_sql
        assert second_params["value_after"] == "alice"

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=False)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_uses_direct_write_service_when_legacy_client_is_disabled(
        self,
        mock_analytics_cls,
        mock_legacy_enabled,
        auth_client,
        observe_project,
    ):
        mock_analytics_cls.return_value.execute_ch_query.return_value = MagicMock(
            data=[{"val": "gpt-4o"}]
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=model&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {"value": "gpt-4o", "label": "gpt-4o"}
        ]
        mock_analytics_cls.assert_called_once_with()
        mock_legacy_enabled.assert_not_called()

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_end_user_dimension_failure_is_sanitized_503(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        mock_analytics_cls.return_value.execute_ch_query.side_effect = NetworkError(
            "private end-users ClickHouse host"
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=user_id&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 503
        payload = json.dumps(response.json())
        assert "temporarily unavailable" in payload
        assert response.json()["code"] == "service_unavailable"
        assert "private end-users" not in payload

    @pytest.mark.parametrize(
        "exc",
        [
            ServerException("private timeout query and stack", code=159),
            ServerException("private memory query and stack", code=241),
            ServerException("private byte-limit query and stack", code=307),
            ServerException("private heterogeneous query and stack", code=386),
            NetworkError("private dashboard ClickHouse host"),
        ],
        ids=["code-159", "code-241", "code-307", "code-386", "network"],
    )
    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_system_metric_unavailable_is_sanitized_503(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        exc,
        auth_client,
        observe_project,
    ):
        mock_analytics_cls.return_value.execute_ch_query.side_effect = exc

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=model&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 503
        payload = json.dumps(response.json())
        assert "temporarily unavailable" in payload
        assert response.json()["code"] == "service_unavailable"
        assert "private" not in payload
        settings = mock_analytics_cls.return_value.execute_ch_query.call_args.kwargs[
            "settings"
        ]
        assert settings["timeout_overflow_mode"] == "throw"
        assert settings["read_overflow_mode"] == "throw"

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_system_metric_cardinality_cap_is_explicit_sample(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        mock_analytics_cls.return_value.execute_ch_query.return_value = MagicMock(
            data=[{"val": f"model-{index:03d}"} for index in range(501)]
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=model&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 200
        payload = response.json()["result"]
        assert len(payload["values"]) == 500
        assert payload["query_complete"] is False
        assert payload["query_status"] == "sampled"
        assert payload["query_error_code"] == "sample_limit"

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_tag_uses_direct_write_tags_json(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        mock_analytics_cls.return_value.execute_ch_query.return_value = MagicMock(
            data=[{"val": "production"}]
        )

        response = auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=tag&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        assert response.status_code == 200
        sql_arg = mock_analytics_cls.return_value.execute_ch_query.call_args.args[0]
        assert "argMax(tuple(tags), _version).1 AS raw_value" in sql_arg
        assert (
            "arrayJoin(JSONExtract(latest_spans.raw_value, 'Array(String)'))" in sql_arg
        )
        assert "trace_tags" not in sql_arg

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_filter_values_session_bounds_scan_on_aliased_column(
        self,
        mock_analytics_cls,
        _mock_ch_enabled,
        auth_client,
        observe_project,
    ):
        """Session values collapse latest state before the remap join."""
        mock_result = MagicMock()
        mock_result.data = [{"val": str(uuid.uuid4())}]
        mock_analytics_cls.return_value.execute_ch_query.return_value = mock_result

        auth_client.get(
            "/tracer/dashboard/filter_values/"
            "?metric_name=session&metric_type=system_metric"
            f"&project_ids={observe_project.id}&source=traces"
        )

        sql_arg = mock_analytics_cls.return_value.execute_ch_query.call_args[0][0]
        assert "start_time >= %(window_start)s" in sql_arg
        assert "argMax(tuple(trace_session_id), _version).1 AS raw_value" in sql_arg
        assert "trace_session_id_remap" in sql_arg


class TestChartsView:
    @pytest.mark.django_db
    def test_generated_chart_crud_routes_return_method_guards(self, auth_client):
        chart_id = uuid.uuid4()
        payload = {
            "project_id": str(uuid.uuid4()),
            "interval": "day",
            "property": "average",
            "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
        }
        calls = [
            auth_client.get("/tracer/charts/"),
            auth_client.post("/tracer/charts/", payload, format="json"),
            auth_client.get(f"/tracer/charts/{chart_id}/"),
            auth_client.put(f"/tracer/charts/{chart_id}/", payload, format="json"),
            auth_client.patch(
                f"/tracer/charts/{chart_id}/", {"property": "p95"}, format="json"
            ),
            auth_client.delete(f"/tracer/charts/{chart_id}/"),
        ]

        for response in calls:
            assert response.status_code == 405
            assert "fetch_graph" in response.json()["detail"]

    @pytest.mark.django_db
    @patch("tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService")
    def test_fetch_eval_graph_rejects_config_from_another_project_before_ch(
        self,
        mock_analytics_cls,
        auth_client,
        observe_project,
        custom_eval_config,
    ):
        """A raw choice-eval read must not rely on the logger for project scope."""

        template = custom_eval_config.eval_template
        template.config = {"output": "CHOICES"}
        template.choices = ["foreign-choice"]
        template.save(update_fields=["config", "choices"])

        query = urlencode(
            {
                "project_id": str(observe_project.id),
                "interval": "day",
                "property": "average",
                "req_data_config": json.dumps(
                    {"id": str(custom_eval_config.id), "type": "EVAL"}
                ),
            }
        )

        response = auth_client.get(f"/tracer/charts/fetch_graph/?{query}")

        assert response.status_code == 400
        assert "Evaluation config is not available for this project" in str(
            response.json()
        )
        mock_analytics_cls.assert_not_called()

    @pytest.mark.django_db
    @patch("tracer.views.charts.get_eval_graph_data")
    def test_fetch_eval_graph_does_not_fall_back_or_expose_ch_error(
        self,
        mock_eval_graph,
        auth_client,
        observe_project,
        custom_eval_config,
    ):
        custom_eval_config.project = observe_project
        custom_eval_config.save(update_fields=["project"])
        custom_eval_config.eval_template.config = {"output": "Pass/Fail"}
        custom_eval_config.eval_template.save(update_fields=["config"])
        mock_eval_graph.side_effect = EvalGraphReadError(
            "secret ClickHouse host and stack"
        )

        query = urlencode(
            {
                "project_id": str(observe_project.id),
                "interval": "day",
                "property": "average",
                "req_data_config": json.dumps(
                    {"id": str(custom_eval_config.id), "type": "EVAL"}
                ),
            }
        )

        with patch(
            "tracer.utils.graphs_optimized.ObservationSpan.objects.filter"
        ) as pg_filter:
            response = auth_client.get(f"/tracer/charts/fetch_graph/?{query}")

        assert response.status_code == 503
        payload = str(response.json())
        assert "temporarily unavailable" in payload
        assert "secret ClickHouse host" not in payload
        mock_eval_graph.assert_called_once()
        pg_filter.assert_not_called()

    @pytest.mark.django_db
    @patch("tracer.views.charts.get_system_metric_data")
    def test_fetch_graph_supports_single_system_metric(
        self, mock_system_metric_data, auth_client, observe_project
    ):
        mock_system_metric_data.return_value = {
            "metric_name": "latency",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }

        query = urlencode(
            {
                "project_id": str(observe_project.id),
                "interval": "day",
                "property": "average",
                "req_data_config": json.dumps(
                    {"id": "latency", "type": "SYSTEM_METRIC"}
                ),
            }
        )

        response = auth_client.get(f"/tracer/charts/fetch_graph/?{query}")

        assert response.status_code == 200
        assert response.json()["result"]["metric_name"] == "latency"
        mock_system_metric_data.assert_called_once()
        assert mock_system_metric_data.call_args.kwargs["system_metric_filters"] == {
            "project_id": str(observe_project.id)
        }

    @pytest.mark.django_db
    @patch("tracer.views.charts.get_system_metric_data")
    def test_fetch_graph_rejects_sampled_payload_even_with_legacy_opt_in(
        self, mock_system_metric_data, auth_client, observe_project
    ):
        mock_system_metric_data.return_value = {
            "metric_name": "latency",
            "data": [{"timestamp": "2026-08-03T00:00:00Z", "value": 12}],
            "query_complete": False,
            "query_status": "sampled",
            "query_error_code": "sample_limit",
            "query_sampling_strategy": "time_stratified_latest_state",
            "query_sampling_strata": 8,
            "query_sampling_strata_completed": 8,
        }
        params = {
            "project_id": str(observe_project.id),
            "interval": "day",
            "property": "average",
            "req_data_config": json.dumps({"id": "latency", "type": "SYSTEM_METRIC"}),
        }

        legacy_response = auth_client.get(
            f"/tracer/charts/fetch_graph/?{urlencode(params)}"
        )
        opted_in_response = auth_client.get(
            f"/tracer/charts/fetch_graph/?{urlencode({**params, 'allow_sampled': 'true'})}"
        )

        assert legacy_response.status_code == 503
        assert opted_in_response.status_code == 503
        assert "temporarily unavailable" in str(opted_in_response.json())

    @pytest.mark.django_db
    @pytest.mark.django_db
    @patch("tracer.views.charts.get_system_metric_data")
    def test_fetch_graph_rejects_same_org_other_workspace_project(
        self, mock_system_metric_data, auth_client, organization, user
    ):
        other_workspace = Workspace.objects.create(
            name="Other workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        other_project = Project.objects.create(
            name="Other workspace observe project",
            organization=organization,
            workspace=other_workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )

        query = urlencode(
            {
                "project_id": str(other_project.id),
                "interval": "day",
                "property": "average",
                "req_data_config": json.dumps(
                    {"id": "latency", "type": "SYSTEM_METRIC"}
                ),
            }
        )

        response = auth_client.get(f"/tracer/charts/fetch_graph/?{query}")

        assert response.status_code == 400
        assert "Project does not exist" in str(response.json())
        mock_system_metric_data.assert_not_called()


# ===========================================================================
# DashboardQueryBuilder
# ===========================================================================


class TestDashboardQueryBuilder:
    def test_system_metric_query(self, sample_query_config):
        builder = DashboardQueryBuilder(sample_query_config)
        queries = builder.build_all_queries()
        assert len(queries) == 1
        sql, params, metric_info = queries[0]
        assert "latency_ms" in sql
        assert "avg" in sql.lower()
        assert "toStartOfDay" in sql
        assert params["project_ids"] == sample_query_config["project_ids"]

    def test_system_metric_query_prunes_partitions(self, sample_query_config):
        """Spans-based queries must bound created_at (the partition key) so a
        windowed query prunes old partitions instead of scanning all history."""
        builder = DashboardQueryBuilder(sample_query_config)
        sql, _, _ = builder.build_all_queries()[0]
        # partition-prune bound on the partition key is present
        assert "created_at >= %(start_date)s - INTERVAL 1 DAY" in sql
        # and the precise event-time window is still enforced (correctness)
        assert "start_time >= %(start_date)s" in sql
        assert "start_time < %(end_date)s" in sql

    def test_v2_root_latency_uses_ch25_start_time_partition_and_projection_shape(
        self, sample_query_config
    ):
        """CH25 must not retain the legacy created_at partition hint.

        The v2 table is partitioned by start_time and proj_root_spans does not
        project created_at. Keeping that redundant predicate forces this common
        root-latency metric back to the base table.
        """
        builder = DashboardQueryBuilderV2(sample_query_config)
        sql, _, _ = builder.build_all_queries()[0]

        assert "created_at >=" not in sql
        assert "FROM spans" in sql
        assert "FINAL" not in without_query_settings(sql)
        assert "start_time >= %(start_date)s" in sql
        assert "start_time < %(end_date)s" in sql
        assert "project_id IN %(project_ids)s" in sql
        assert "is_deleted = 0" in sql
        assert "(parent_span_id IS NULL OR parent_span_id = '')" in sql
        assert "avg(latency_ms) AS value" in sql
        assert "optimize_use_projections = 1" in sql
        assert "optimize_aggregation_in_order = 1" in sql

    def test_v2_raw_attribute_dashboard_paths_use_ch25_start_time_partition(
        self, sample_query_config, settings
    ):
        """Custom metrics and raw attribute breakdowns share the v2 bound."""

        custom_metric_config = {
            **sample_query_config,
            "metrics": [
                {
                    "id": "final_status",
                    "name": "final_status",
                    "type": "custom_attribute",
                    "attribute_key": "final_status",
                    "attribute_type": "string",
                    "aggregation": "count_distinct",
                }
            ],
        }
        custom_sql, custom_params, custom_info = DashboardQueryBuilderV2(
            custom_metric_config
        ).build_all_queries()[0]

        breakdown_config = {
            **sample_query_config,
            "breakdowns": [
                {
                    "type": "custom_attribute",
                    "name": "final_status",
                    "source": "traces",
                    "attribute_type": "string",
                }
            ],
        }
        breakdown_sql, breakdown_params, breakdown_info = DashboardQueryBuilderV2(
            breakdown_config
        ).build_all_queries()[0]

        for sql, params, metric_info in (
            (custom_sql, custom_params, custom_info),
            (breakdown_sql, breakdown_params, breakdown_info),
        ):
            assert "created_at >=" not in sql
            assert "start_time >= %(start_date)s" in sql
            assert "start_time < %(end_date)s" in sql
            assert "project_id IN %(project_ids)s" in sql
            assert "is_deleted = 0" in sql
            assert "mapContains(attrs_string" in sql
            assert "_raw_attr_candidate_limit" not in sql
            assert not any(key.startswith("_raw_attr_slice_") for key in params)
            assert "query_status" not in metric_info

        assert "uniqExact(attrs_string" in custom_sql
        assert "parent_span_id" not in custom_sql
        assert "(parent_span_id IS NULL OR parent_span_id = '')" in breakdown_sql

    def test_obsolete_raw_attribute_sampling_is_absent_from_both_builders(
        self, sample_query_config, settings
    ):
        custom_metric = {
            "id": "final_status",
            "name": "final_status",
            "type": "custom_attribute",
            "attribute_key": "final_status",
            "attribute_type": "string",
            "aggregation": "count_distinct",
        }

        v1_sql, _, v1_info = DashboardQueryBuilder(
            {**sample_query_config, "metrics": [custom_metric]}
        ).build_all_queries()[0]
        system_sql, _, system_info = DashboardQueryBuilderV2(
            sample_query_config
        ).build_all_queries()[0]

        assert "_raw_attr_candidate_limit" not in v1_sql
        assert "query_status" not in v1_info
        assert "_raw_attr_candidate_limit" not in system_sql
        assert "query_status" not in system_info

    def test_raw_attribute_exact_read_is_the_strict_default(
        self, sample_query_config, settings
    ):
        config = {
            **sample_query_config,
            "allow_sampled": False,
            "metrics": [
                {
                    "id": "final_status",
                    "name": "final_status",
                    "type": "custom_attribute",
                    "attribute_key": "final_status",
                    "attribute_type": "string",
                    "aggregation": "count_distinct",
                }
            ],
        }

        builder = DashboardQueryBuilderV2(config)
        metric_info = builder.metric_info(config["metrics"][0])
        sql, params = builder.build_metric_query(config["metrics"][0])

        assert "query_complete" not in metric_info
        assert "query_status" not in metric_info
        assert "query_error_code" not in metric_info
        assert "FROM spans" in sql
        assert "mapContains(attrs_string, %(custom_metric_attr_key)s)" in sql
        assert params["custom_metric_attr_key"] == "final_status"
        assert "_raw_attr_candidate_limit" not in sql
        assert not any(key.startswith("_raw_attr_slice_") for key in params)

    def test_strict_raw_attribute_breakdown_and_filter_are_exact(
        self, sample_query_config, settings
    ):
        canonical_filter = {
            "column_id": "final_status",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "Rechazado",
            },
        }
        internal_filter = {
            "metric_type": "custom_attribute",
            "metric_name": "final_status",
            "operator": "equal_to",
            "value": "Rechazado",
            "attribute_type": "string",
            "canonical_filter": canonical_filter,
        }
        config = {
            **sample_query_config,
            "allow_sampled": False,
            "filters": [internal_filter],
            "breakdowns": [
                {
                    "type": "custom_attribute",
                    "name": "country",
                    "source": "traces",
                    "attribute_type": "string",
                }
            ],
        }

        sql, params, metric_info = DashboardQueryBuilderV2(config).build_all_queries()[
            0
        ]

        assert "attrs_string[%(_custom_bd_key_0)s] AS breakdown_value" in sql
        assert "lowerUTF8(toString(attrs_string[%(latest_filter_key_0)s]))" in sql
        assert "mapContains(attrs_string, %(_custom_bd_key_0)s)" in sql
        assert params["_custom_bd_key_0"] == "country"
        assert "rechazado" in params.values()
        assert "_raw_attr_candidate_limit" not in sql
        assert not any(key.startswith("_raw_attr_slice_") for key in params)
        assert "query_status" not in metric_info

    def test_raw_attribute_exact_reads_cover_legacy_metric_and_scalar_filter_gaps(
        self, sample_query_config, settings
    ):
        canonical_filter = {
            "column_id": "final_status",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "Rechazado",
            },
        }
        internal_filter = {
            "metric_type": "custom_attribute",
            "metric_name": "final_status",
            "operator": "equal_to",
            "value": "Rechazado",
            "attribute_type": "string",
            "canonical_filter": canonical_filter,
        }

        unknown_sql, unknown_params, unknown_info = _build_v2_metric_for_snapshot_mode(
            {
                **sample_query_config,
                "metrics": [
                    {
                        "name": "legacy_numeric_attribute",
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
            },
            latest_state=True,
        )
        filtered_sql, filtered_params, filtered_info = (
            _build_v2_metric_for_snapshot_mode(
                {**sample_query_config, "filters": [internal_filter]},
                latest_state=True,
            )
        )

        for sql, params, info in (
            (unknown_sql, unknown_params, unknown_info),
            (filtered_sql, filtered_params, filtered_info),
        ):
            assert "_raw_attr_candidate_limit" not in sql
            assert not any(key.startswith("_raw_attr_slice_") for key in params)
            assert "query_status" not in info
        assert "latest_custom_metric_spans AS" in unknown_sql
        assert "FROM spans FINAL" not in unknown_sql
        assert "FROM spans AS custom_metric_source FINAL" in unknown_sql
        assert "tupleElement(latest_metric_state, 1) = 0" in unknown_sql
        assert "tupleElement(latest_metric_state, 3) = 1" in unknown_sql
        assert "dashboard_filter_candidate_identities AS" in filtered_sql
        assert "FROM spans FINAL" not in filtered_sql
        assert "LIMIT 1 BY" not in filtered_sql
        assert "HAVING max(dashboard_replay_source._version)" in filtered_sql
        assert "tuple(" in filtered_sql
        assert "IN (" in filtered_sql
        assert "attrs_number" in unknown_sql
        assert "legacy_numeric_attribute" in unknown_params.values()
        assert "attrs_string" in filtered_sql
        assert "Rechazado" not in filtered_sql
        assert "rechazado" in filtered_params.values()
        assert any(
            key.startswith("dashboard_candidate_latest_filter_")
            for key in filtered_params
        )

    @pytest.mark.parametrize(
        "attribute_key", ["call.total_turns", "legacy_numeric_attribute"]
    )
    def test_numeric_custom_metric_final_replay_keeps_key_removals_and_tombstones(
        self, sample_query_config, settings, attribute_key
    ):
        metric = {
            "id": "call.total_turns",
            "name": "call.total_turns",
            "type": "custom_attribute",
            "attribute_key": attribute_key,
            "attribute_type": "number",
            "aggregation": "avg",
        }
        sql, params, _ = _build_v2_metric_for_snapshot_mode(
            {**sample_query_config, "metrics": [metric]},
            latest_state=True,
        )
        replay, live = sql.split("), live_custom_metric_spans AS (", 1)
        assert "FROM spans AS custom_metric_source FINAL" in replay
        prewhere = replay.split("PREWHERE", 1)[1]
        assert "custom_metric_source.project_id IN %(project_ids)s" in prewhere
        assert "toStartOfHour(custom_metric_source.start_time)" in prewhere
        assert "toDateTime64(" in prewhere
        assert "attrs_number" not in prewhere
        assert "is_deleted" not in prewhere
        assert "indexHint(" not in prewhere
        assert params["custom_metric_attr_key"] == attribute_key
        assert (
            "mapContains(" in replay and "custom_metric_source.attrs_number" in replay
        )
        assert "tupleElement(latest_metric_state, 1) = 0" in live
        assert "tupleElement(latest_metric_state, 3) = 1" in live
        assert "tupleElement(latest_metric_state, 2) >= %(start_date)s" in live
        assert "tupleElement(latest_metric_state, 2) < %(end_date)s" in live

    def test_time_to_first_token_exact_read_uses_metric_key(
        self, sample_query_config, settings
    ):
        metric = {
            "id": "time_to_first_token",
            "name": "time_to_first_token",
            "type": "system_metric",
            "aggregation": "avg",
        }

        sql, params, metric_info = _build_v2_metric_for_snapshot_mode(
            {**sample_query_config, "metrics": [metric]},
            latest_state=True,
        )

        assert "FROM spans AS finalized FINAL" in sql
        assert "arrayJoin([finalized.start_time])" in sql
        assert "attrs_number['gen_ai.server.time_to_first_token']" in sql
        assert not any(key.startswith("_raw_attr_") for key in params)
        assert "query_status" not in metric_info

    def test_canonical_boolean_array_and_map_filters_compile_together(
        self, sample_query_config, settings
    ):
        canonical_filters = [
            {
                "column_id": "is_final",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": True,
                },
            },
            {
                "column_id": "labels",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "array",
                    "filter_op": "contains",
                    "filter_value": ["vip", True, 2],
                },
            },
            {
                "column_id": "routing",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "map",
                    "filter_op": "equals",
                    "filter_value": {"tier": "gold", "enabled": True},
                },
            },
        ]
        config = _normalize_dashboard_query_filters(
            {**sample_query_config, "filters": canonical_filters}
        )

        sql, params, metric_info = _build_v2_metric_for_snapshot_mode(
            config,
            latest_state=True,
        )

        assert "mapContains(attrs_bool" in sql
        assert "JSONExtractArrayRaw(attributes_extra" in sql
        assert "JSONExtractRaw(attributes_extra" in sql
        assert "JSONLength(JSONExtractRaw(attributes_extra" in sql
        # The positive boolean equality is an exhaustive candidate witness.
        # Array/map predicates remain outside the replay source and are still
        # applied exactly after every candidate identity resolves to latest.
        assert "dashboard_filter_candidate_identities AS" in sql
        assert "FROM spans FINAL" not in sql
        assert "LIMIT 1 BY" not in sql
        assert "HAVING max(dashboard_replay_source._version)" in sql
        # Overflow-JSON attribute filters read attributes_extra after replay,
        # so the winner tuple must carry that column for this shape alone.
        assert "dashboard_candidate_source.attributes_extra" in sql
        assert not any(key.startswith("_raw_attr_") for key in params)
        assert "query_status" not in metric_info
        assert "True" not in sql
        assert 1 in params.values()

    def test_legacy_is_not_set_filter_does_not_require_candidate_key_presence(
        self, sample_query_config, settings
    ):
        legacy_filter = {
            "metric_type": "custom_attribute",
            "metric_name": "optional_status",
            "operator": "is_not_set",
            "value": None,
            "attribute_type": "string",
        }

        sql, params, metric_info = _build_v2_metric_for_snapshot_mode(
            {**sample_query_config, "filters": [legacy_filter]},
            latest_state=True,
        )

        assert "attrs_string[%(_legacy_attr_key_0)s] = ''" in sql
        assert params["_legacy_attr_key_0"] == "optional_status"
        assert "_raw_attr_presence_key_0" not in params
        assert "FROM spans AS finalized FINAL" in sql
        assert "arrayJoin([finalized.start_time])" in sql
        assert "query_status" not in metric_info

    def test_negative_canonical_attribute_filter_keeps_full_exact_source(
        self, sample_query_config, settings
    ):
        config = _normalize_dashboard_query_filters(
            {
                **sample_query_config,
                "filters": [
                    {
                        "column_id": "conversation.transcript.0.message.content",
                        "filter_config": {
                            "col_type": "SPAN_ATTRIBUTE",
                            "filter_type": "text",
                            "filter_op": "not_equals",
                            "filter_value": "a long exact transcript value",
                        },
                    }
                ],
            }
        )

        sql, params, metric_info = _build_v2_metric_for_snapshot_mode(
            config,
            latest_state=True,
        )

        assert "dashboard_filter_candidate_identities AS" not in sql
        assert "FROM spans AS finalized FINAL" in sql
        assert "arrayJoin([finalized.start_time])" in sql
        assert "a long exact transcript value" in params.values()
        assert "query_status" not in metric_info

    def test_positive_text_candidate_replays_latest_then_reapplies_exact_filter(
        self, sample_query_config, settings
    ):
        key = "conversation.recording.mono.combined"
        value = "https://storage.example.test/a/very/long/recording.wav"
        config = _normalize_dashboard_query_filters(
            {
                **sample_query_config,
                "filters": [
                    {
                        "column_id": key,
                        "filter_config": {
                            "col_type": "SPAN_ATTRIBUTE",
                            "filter_type": "text",
                            "filter_op": "equals",
                            "filter_value": value,
                        },
                    }
                ],
            }
        )

        sql, params, metric_info = _build_v2_metric_for_snapshot_mode(
            config,
            latest_state=True,
        )
        compact_sql = " ".join(sql.split())

        assert "dashboard_filter_candidate_identities AS" in sql
        assert "FROM spans FINAL" not in sql
        assert "dashboard_replay_source._version DESC" not in sql
        assert "LIMIT 1 BY" not in sql
        assert (
            "FROM spans AS dashboard_replay_source "
            "INNER JOIN dashboard_filter_candidate_identities "
            "AS dashboard_candidate_state "
            "ON dashboard_replay_source.project_id "
            "= dashboard_candidate_state.project_id "
            "AND dashboard_replay_source.observation_type "
            "= dashboard_candidate_state.observation_type "
            "AND dashboard_replay_source.service_name "
            "= dashboard_candidate_state.service_name "
            "AND toStartOfHour(dashboard_replay_source.start_time) "
            "= dashboard_candidate_state.identity_hour "
            "AND dashboard_replay_source.trace_id "
            "= dashboard_candidate_state.trace_id "
            "AND dashboard_replay_source.id = dashboard_candidate_state.id"
            in compact_sql
        )
        # The candidate witness and outer exact predicate have separate
        # bindings, so candidate discovery cannot replace exact semantics.
        assert value in params.values()
        assert any(
            name.startswith("dashboard_candidate_latest_filter_")
            and bound_value == value
            for name, bound_value in params.items()
        )
        assert any(
            name.startswith("latest_filter_") and bound_value == value
            for name, bound_value in params.items()
        )
        assert "query_status" not in metric_info

    def test_legacy_boolean_filter_uses_boolean_map_in_exact_read(
        self, sample_query_config, settings
    ):
        legacy_filter = {
            "metric_type": "custom_attribute",
            "metric_name": "is_final",
            "operator": "equal_to",
            "value": True,
            "attribute_type": "boolean",
        }

        sql, params, metric_info = _build_v2_metric_for_snapshot_mode(
            {**sample_query_config, "filters": [legacy_filter]},
            latest_state=True,
        )

        assert "attrs_bool[%(_legacy_attr_key_0)s] = %(f_0_val)s" in sql
        assert params["_legacy_attr_key_0"] == "is_final"
        assert "_raw_attr_presence_key_0" not in params
        assert "attrs_string[%(_legacy_attr_key_0)s]" not in sql
        assert params["f_0_val"] is True
        assert "FROM spans AS finalized FINAL" in sql
        assert "arrayJoin([finalized.start_time])" in sql
        assert "query_status" not in metric_info

    def test_long_minute_window_is_exact_without_candidate_truncation(
        self, sample_query_config, settings
    ):
        custom_metric = {
            "id": "final_status",
            "name": "final_status",
            "type": "custom_attribute",
            "attribute_key": "final_status",
            "attribute_type": "string",
            "aggregation": "count_distinct",
        }
        config = {
            **sample_query_config,
            "granularity": "minute",
            "time_range": {
                "custom_start": "2025-01-01T00:00:00Z",
                "custom_end": "2026-01-01T00:00:00Z",
            },
            "metrics": [custom_metric],
        }

        sql, params, metric_info = _build_v2_metric_for_snapshot_mode(
            config,
            latest_state=True,
        )

        assert "HAVING max(dashboard_replay_source._version)" in sql
        assert "LIMIT 1 BY" not in sql
        assert "UNION ALL" not in sql
        assert "LIMIT %(_raw_attr_" not in sql
        assert not any(key.startswith("_raw_attr_") for key in params)
        assert params["start_date"] == datetime(2025, 1, 1, tzinfo=UTC)
        assert params["end_date"] == datetime(2026, 1, 1, tzinfo=UTC)
        assert "query_status" not in metric_info
        stripped = without_query_settings(sql)
        assert "SETTINGS" not in stripped
        assert "HAVING max(dashboard_replay_source._version)" in stripped
        assert "LIMIT 1 BY" not in stripped

    def test_raw_attribute_exact_source_keeps_latest_state_inside_id_remap(
        self, sample_query_config, settings
    ):
        config = {
            **sample_query_config,
            "metrics": [
                {
                    "id": "final_status",
                    "name": "final_status",
                    "type": "custom_attribute",
                    "attribute_key": "final_status",
                    "attribute_type": "string",
                    "aggregation": "count_distinct",
                    "filters": [
                        {
                            "metric_type": "system_metric",
                            "metric_name": "session",
                            "operator": "equal_to",
                            "value": "00000000-0000-4000-8000-000000000002",
                        }
                    ],
                }
            ],
        }

        sql, params, metric_info = _build_v2_metric_for_snapshot_mode(
            config,
            latest_state=True,
        )

        assert "trace_session_id_remap" in sql
        assert "FROM spans AS sp FINAL" in sql
        assert "FROM spans AS sp FINAL" in without_query_settings(sql)
        assert "_raw_attr_candidate_limit" not in sql
        assert not any(key.startswith("_raw_attr_") for key in params)
        assert "query_status" not in metric_info

    def test_exact_raw_read_ignores_non_trace_filter_and_breakdown_sources(
        self, sample_query_config, settings
    ):
        config = {
            **sample_query_config,
            "filters": [
                {
                    "metric_type": "custom_attribute",
                    "metric_name": "dataset_only_key",
                    "operator": "equal_to",
                    "value": "ignored",
                    "attribute_type": "string",
                    "source": "datasets",
                }
            ],
            "breakdowns": [
                {
                    "type": "custom_attribute",
                    "name": "simulation_only_key",
                    "attribute_type": "string",
                    "source": "simulation",
                }
            ],
        }

        sql, params, metric_info = DashboardQueryBuilderV2(config).build_all_queries()[
            0
        ]

        assert "_raw_attr_candidate_limit" not in params
        assert "dataset_only_key" not in sql
        assert "simulation_only_key" not in sql
        assert "query_status" not in metric_info

    def test_exact_builder_never_emits_obsolete_sampling_metadata(
        self, sample_query_config, settings
    ):
        config = {
            **sample_query_config,
            "metrics": [
                {
                    "id": "final_status",
                    "name": "final_status",
                    "type": "custom_attribute",
                    "attribute_key": "final_status",
                    "attribute_type": "string",
                    "aggregation": "count_distinct",
                }
            ],
        }
        builder = DashboardQueryBuilderV2(config)
        metric_info = builder.metric_info(config["metrics"][0])

        trace_payload = builder.format_results([(metric_info, [])])
        base_formatter = DashboardQueryBuilderBase(config)
        merged_metric = base_formatter._format_metric_result(
            metric_info,
            [],
            [],
            {},
        )

        for formatted_metric in (trace_payload["metrics"][0], merged_metric):
            assert "query_status" not in formatted_metric
            assert "query_sampled" not in formatted_metric
            assert "query_error_code" not in formatted_metric
            assert "query_sampling_strategy" not in formatted_metric
            assert "query_sampling_interval_seconds" not in formatted_metric
            assert "query_sample_limit" not in formatted_metric
            assert "query_sample_per_bucket" not in formatted_metric

        serializer = DashboardQueryApiResponseSerializer(
            data={"status": True, "result": trace_payload}
        )
        assert serializer.is_valid(), serializer.errors

    def test_queued_pending_payload_keeps_query_queued(self):
        now = "2026-09-01T00:00:00+00:00"
        pending = {
            "metrics": [],
            "time_range": {"start": now, "end": now},
            "granularity": "day",
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
            "query_refreshing": True,
            "query_refresh_failed": False,
            "query_queued": True,
        }

        serializer = DashboardQueryApiResponseSerializer(
            data={"status": True, "result": pending}
        )

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["result"]["query_queued"] is True

    def test_breakdown_query_prunes_partitions(self):
        """A latency average broken down by a custom span attribute must emit
        the created_at partition-prune bound while preserving the start_time
        window."""
        config = {
            "project_ids": [str(uuid.uuid4())],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "filters": [],
            "breakdowns": [
                {
                    "name": "final_status",
                    "type": "custom_attribute",
                    "source": "traces",
                    "display_name": "final_status",
                    "attribute_type": "string",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        sql, _, _ = builder.build_all_queries()[0]
        assert "created_at >= %(start_date)s - INTERVAL 1 DAY" in sql
        assert "start_time >= %(start_date)s" in sql
        # the breakdown is still applied (real call path intact)
        assert "breakdown_value" in sql

    def test_all_system_metrics(self):
        for metric_name in SYSTEM_METRICS:
            config = {
                "project_ids": ["proj1"],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": metric_name,
                        "name": metric_name,
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
            }
            builder = DashboardQueryBuilder(config)
            queries = builder.build_all_queries()
            assert len(queries) == 1

    def test_all_aggregations(self):
        for agg_name in AGGREGATIONS:
            config = {
                "project_ids": ["proj1"],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": agg_name,
                    }
                ],
            }
            builder = DashboardQueryBuilder(config)
            queries = builder.build_all_queries()
            assert len(queries) == 1

    def test_eval_metric_query(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "hour",
            "time_range": {"preset": "today"},
            "metrics": [
                {
                    "id": "e1",
                    "name": "accuracy",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "output_type": "SCORE",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 1
        sql, params, _ = queries[0]
        assert "usage_apicalllog" in sql
        assert "eval_score" in sql

    def test_eval_metric_pass_fail(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e2",
                    "name": "pass_rate",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "output_type": "PASS_FAIL",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "eval_output_str" in sql
        assert "eval_score" in sql

    def test_eval_pass_fail_filter_uses_canonical_label_coercion(self):
        eval_id = str(uuid.uuid4())
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "pass-rate-filtered",
                    "name": "pass_rate",
                    "type": "eval_metric",
                    "config_id": eval_id,
                    "output_type": "PASS_FAIL",
                    "aggregation": "avg",
                    "filters": [
                        {
                            "metric_type": "eval_metric",
                            "metric_name": eval_id,
                            "operator": "str_contains",
                            "value": 0,
                            "output_type": "PASS_FAIL",
                        }
                    ],
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "'Passed', 'Failed'" in sql
        assert params["_evf_0_val"] == "%Failed%"

    @pytest.mark.parametrize(
        ("operator", "value", "expected"),
        [
            ("equal_to", "Passed", "Passed"),
            ("equal_to", "Failed", "Failed"),
            ("equal_to", True, "Passed"),
            ("equal_to", 0.0, "Failed"),
            ("contains", ["Passed", "Failed"], ["Passed", "Failed"]),
            ("contains", [1.0, 0.0], ["Passed", "Failed"]),
        ],
    )
    def test_eval_pass_fail_filter_accepts_public_and_legacy_values(
        self, operator, value, expected
    ):
        eval_id = str(uuid.uuid4())
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "pass-rate-filtered",
                    "name": "pass_rate",
                    "type": "eval_metric",
                    "config_id": eval_id,
                    "output_type": "PASS_FAIL",
                    "aggregation": "avg",
                    "filters": [
                        {
                            "metric_type": "eval_metric",
                            "metric_name": eval_id,
                            "operator": operator,
                            "value": value,
                            "output_type": "PASS_FAIL",
                        }
                    ],
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilder(config).build_all_queries()[0]

        assert "if((e.eval_score >= 1.0" in sql
        assert "'Passed', 'Failed')" in sql
        assert params["_evf_0_val"] == expected

    def test_eval_pass_fail_canonical_filter_and_joined_paths_use_labels(self):
        eval_id = str(uuid.uuid4())
        joined_eval_id = str(uuid.uuid4())
        config = _normalize_dashboard_query_filters(
            {
                "project_ids": ["proj1"],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "pass-rate-filtered",
                        "name": "pass_rate",
                        "type": "eval_metric",
                        "config_id": eval_id,
                        "output_type": "PASS_FAIL",
                        "aggregation": "avg",
                        "filters": [
                            {
                                "column_id": joined_eval_id,
                                "output_type": "PASS_FAIL",
                                "filter_config": {
                                    "col_type": "EVAL_METRIC",
                                    "filter_type": "text",
                                    "filter_op": "in",
                                    "filter_value": ["Passed"],
                                },
                            }
                        ],
                    }
                ],
                "breakdowns": [
                    {
                        "name": eval_id,
                        "type": "eval_metric",
                        "config_id": eval_id,
                        "output_type": "PASS_FAIL",
                    },
                    {
                        "name": joined_eval_id,
                        "type": "eval_metric",
                        "config_id": joined_eval_id,
                        "output_type": "PASS_FAIL",
                    },
                ],
            }
        )

        sql, params, _ = DashboardQueryBuilder(config).build_all_queries()[0]

        assert "if((e.eval_score >= 1.0" in sql
        assert sql.count("if((ev_bd1.eval_score >= 1.0") == 2
        assert "ifNull(ev_bd1.eval_matched, 0) = 1" in sql
        compact_sql = " ".join(sql.split())
        latest = "usage_cross_ev_bd1_latest"
        # Rank by visible owner and bucket, but publish only a recorded stamp.
        assert (
            f"ON {latest}_visible.recorded_project_id = {latest}.eval_project_id"
            in compact_sql
        )
        assert f"{latest}_visible.owner_project_id AS owner_project" in sql
        assert f"tuple({latest}.eval_project_id, {latest}.eval_score," in sql
        assert sql.count("argMax(result, tuple(completed_at, attempt_id))") == 1
        assert "GROUP BY owner_project, companion_trace, bucket" in sql
        assert "selected_result.1 AS eval_project_id" in sql
        assert (
            "HAVING selected_result.1 != "
            "toUUID('00000000-0000-0000-0000-000000000000')" in sql
        )
        assert (
            "ON ev_bd1.eval_project_id = e.eval_project_id "
            "AND ev_bd1.eval_trace_id = e.eval_trace_id" in compact_sql
        )
        assert "'Passed', 'Failed'" in sql
        assert params["_evf_0_val"] == ["Passed"]

    @pytest.mark.parametrize("output_type", ["PASS_FAIL", "SCORE", "CHOICE", "CHOICES"])
    def test_cross_eval_breakdown_checks_matched_marker(self, output_type):
        metric = {
            "type": "eval_metric",
            "name": str(uuid.uuid4()),
            "output_type": "SCORE",
            "aggregation": "count",
        }
        breakdown = {**metric, "name": str(uuid.uuid4()), "output_type": output_type}
        config = _single_metric_config(metric, breakdowns=[breakdown])
        for builder_cls in (DashboardQueryBuilder, DashboardQueryBuilderV2):
            sql, _, _ = builder_cls(config).build_all_queries()[0]
            condition = "ifNull(ev_bd0.eval_matched, 0) = 0"
            if output_type in ("CHOICE", "CHOICES"):
                condition += " OR ev_bd0.eval_output_str = ''"
            assert f"if({condition}, '(not set)', " in sql
            assert "toUInt8(1) AS eval_matched" in sql
            assert "ev_bd0.id IS NULL" not in sql

    @pytest.mark.parametrize(
        "builder_cls", [DashboardQueryBuilder, DashboardQueryBuilderV2]
    )
    def test_eval_zero_latency_filter_requires_a_root_span(self, builder_cls):
        metric = {
            "type": "eval_metric",
            "name": str(uuid.uuid4()),
            "aggregation": "count",
        }
        config = _single_metric_config(
            metric, breakdowns=[{"type": "system_metric", "name": "latency"}]
        )
        sql, _ = builder_cls(config).build_metric_query(metric)
        guard = "ifNull(s.span_matched, 0) = 1"
        assert guard not in sql
        assert "'(not set)', toString(s.latency_ms)" in sql

        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "latency",
                "operator": "equal_to",
                "value": 0,
            }
        ]
        sql, params = builder_cls(config).build_metric_query(metric)
        compact_sql = " ".join(sql.split())
        assert "LEFT JOIN ( SELECT *, toUInt8(1) AS span_matched" in compact_sql
        assert f"s.latency_ms = %(_evf_0_val)s AND {guard}" in sql
        assert params["_evf_0_val"] == 0

    def test_eval_metric_compiles_typed_canonical_span_filters(self):
        from model_hub.selectors.eval_usage import _SOURCE_PROJECT_EXPR

        canonical_filters = [
            {
                "column_id": "is_final",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "boolean",
                    "filter_op": "equals",
                    "filter_value": True,
                },
            },
            {
                "column_id": "routing",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "map",
                    "filter_op": "contains",
                    "filter_value": {"tier": "gold"},
                },
            },
        ]
        config = _normalize_dashboard_query_filters(
            {
                "project_ids": ["proj1"],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "typed-eval-filter",
                        "name": "quality",
                        "type": "eval_metric",
                        "config_id": str(uuid.uuid4()),
                        "output_type": "SCORE",
                        "aggregation": "avg",
                    }
                ],
                "filters": canonical_filters,
            }
        )

        sql, params, metric_info = _build_v2_metric_for_snapshot_mode(
            config,
            latest_state=True,
        )

        estimate = DashboardQueryBuilderV2.candidate_estimate_statement(sql)
        assert estimate is not None
        assert "FROM spans AS s FINAL" in estimate
        assert "ORDER BY s.start_time, s.id" in estimate
        assert "LIMIT 1 BY s.project_id, s.trace_id" in estimate
        assert "FROM usage_apicalllog AS usage_trace_candidate" in estimate
        assert "dashboard_replay_source" not in sql
        assert "s.project_id IN %(project_ids)s" in sql
        compact_sql = " ".join(sql.split())
        assert "s.start_time >=" not in compact_sql
        assert "physical.start_time >=" not in compact_sql
        assert (
            "WITH eval_targets AS ( SELECT DISTINCT "
            f"toUUIDOrZero({_SOURCE_PROJECT_EXPR}) AS eval_project_id, "
            "usage_trace_candidate.eval_trace_id FROM usage_apicalllog "
            "AS usage_trace_candidate" in compact_sql
        )
        assert (
            "(physical.project_id, physical.trace_id) IN ( "
            "SELECT eval_project_id, eval_trace_id FROM eval_targets"
        ) in compact_sql
        assert (
            "AND eval_project_id != toUUID('00000000-0000-0000-0000-000000000000')"
            in sql
        )
        assert (
            "ON s.project_id = e.eval_project_id AND s.trace_id = e.eval_trace_id"
            in sql
        )
        assert "mapContains(attrs_bool" in sql
        assert "JSONExtractRaw(attributes_extra" in sql
        assert "True" not in sql
        assert 1 in params.values()
        assert "query_status" not in metric_info

    def test_eval_metric_legacy_boolean_filter_uses_boolean_map(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "legacy-boolean-eval-filter",
                    "name": "quality",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "output_type": "SCORE",
                    "aggregation": "avg",
                }
            ],
            "filters": [
                {
                    "metric_type": "custom_attribute",
                    "metric_name": "is_final",
                    "operator": "equal_to",
                    "value": True,
                    "attribute_type": "boolean",
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "s.attrs_bool[%(_evf_0_attr_key)s] = %(_evf_0_val)s" in sql
        assert params["_evf_0_attr_key"] == "is_final"
        assert "s.attrs_string[%(_evf_0_attr_key)s]" not in sql
        assert params["_evf_0_val"] is True

    def test_eval_metric_string_dimension_keeps_numeric_looking_value_as_string(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "numeric-looking-user-eval-filter",
                    "name": "quality",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "output_type": "SCORE",
                    "aggregation": "avg",
                }
            ],
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "user",
                    "operator": "equal_to",
                    "value": "123",
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "if(s.user_id = '', toString(s.end_user_id), s.user_id) =" in sql
        assert params["_evf_0_val"] == "123"
        assert isinstance(params["_evf_0_val"], str)

    def test_eval_metric_legacy_string_attribute_keeps_numeric_value_as_string(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "numeric-looking-attribute-eval-filter",
                    "name": "quality",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "output_type": "SCORE",
                    "aggregation": "avg",
                }
            ],
            "filters": [
                {
                    "metric_type": "custom_attribute",
                    "metric_name": "external_code",
                    "operator": "equal_to",
                    "value": "123",
                    "attribute_type": "string",
                }
            ],
        }

        _, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert params["_evf_0_val"] == "123"
        assert isinstance(params["_evf_0_val"], str)

    def test_eval_metric_sum_uses_output_string_fallback(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e2",
                    "name": "conversation_hallucination",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "aggregation": "sum",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "sum(if(e.eval_output_str = '', NULL" in sql
        assert "lower(e.eval_output_str) IN ('passed', 'pass', 'true', '1')" in sql
        assert "sum(e.eval_score)" not in sql

    def test_eval_metric_avg_keeps_structured_score_rows(self):
        """A structured output is not numeric text, so the numeric-detection
        branch must accept the nested score or every such row is NULLed out.
        """
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e2",
                    "name": "conversation_hallucination",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert (
            "JSONType(e.eval_output_str, 'score') IN ('Double', 'Int64', 'UInt64')"
            in sql
        )

    def test_pass_fail_paths_render_one_shared_predicate(self):
        """The time-series predicate is unchanged to the byte, and the breakdown
        label and the eval filter now render it instead of a 'Passed' literal.
        """
        eval_id = str(uuid.uuid4())
        metric = {
            "id": "e_pf",
            "name": "pass_fail_eval",
            "type": "eval_metric",
            "config_id": eval_id,
            "output_type": "PASS_FAIL",
            "aggregation": "pass_rate",
        }
        builder = DashboardQueryBuilder(
            {
                "project_ids": ["proj1"],
                "organization_id": str(uuid.uuid4()),
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [metric],
                "breakdowns": [metric],
            }
        )

        sql, _, _ = builder.build_all_queries()[0]
        breakdown_expr = builder._resolve_all_breakdowns({})[0]["expr"]
        filter_clauses, _ = builder._build_subquery_filters(
            [
                {
                    "metric_type": "eval_metric",
                    "metric_name": eval_id,
                    "output_type": "PASS_FAIL",
                    "operator": "equal_to",
                    "value": 1.0,
                }
            ],
            {},
            "f_",
        )

        assert (
            "(e.eval_score >= 1.0 OR lower(e.eval_output_str) IN "
            "('passed', 'pass', 'true', '1'))" in sql
        ), "the time-series pass predicate must render exactly as it did before"
        assert (
            "(ev0.eval_score >= 1.0 OR lower(ev0.eval_output_str) IN "
            "('passed', 'pass', 'true', '1'))" in breakdown_expr
        ), "the PASS_FAIL breakdown label must not read a structured row as Fail"
        assert (
            "(eval_score >= 1.0 OR lower(eval_output_str) IN "
            "('passed', 'pass', 'true', '1'))" in filter_clauses[0]
        ), "the PASS_FAIL eval filter must select what the widget labels Pass"

    def test_eval_metric_breakdown_join_scopes_to_workspace_or_organization(self):
        """The eval breakdown join is scoped like the other eval joins: by
        workspace when one is set, otherwise by organization, and it skips
        deleted rows.
        """
        eval_id = str(uuid.uuid4())
        org_id = str(uuid.uuid4())
        workspace_id = str(uuid.uuid4())
        breakdown = {
            "name": "score_eval",
            "type": "eval_metric",
            "config_id": eval_id,
            "output_type": "SCORE",
        }

        def _breakdown_join(config_scope):
            builder = DashboardQueryBuilder(
                {
                    "project_ids": ["proj1"],
                    "granularity": "day",
                    "time_range": {"preset": "7D"},
                    "metrics": [],
                    "breakdowns": [breakdown],
                    **config_scope,
                }
            )
            params = {}
            infos = builder._resolve_all_breakdowns(params)
            assert len(infos) == 1
            assert infos[0]["type"] == "annotation"
            return infos[0]["join"], params

        project_and_trace = (
            " AS ev0 ON ev0.eval_project_id = s.project_id "
            "AND ev0.eval_trace_id = s.trace_id "
        )

        join, params = _breakdown_join(
            {"organization_id": org_id, "workspace_id": workspace_id}
        )
        assert project_and_trace in join
        assert "AND ev0.workspace_id = toUUID(%(workspace_id)s) " in join
        assert "ev0.organization_id" not in join
        assert "usage_ev0_scan.workspace_id = toUUID(%(workspace_id)s) " in join
        assert "usage_ev0_scan.organization_id =" not in join
        assert "FROM usage_apicalllog AS usage_ev0_scan PREWHERE " in join
        assert "usage_apicalllog AS usage_ev0_scan FINAL" not in join
        assert (
            "AND usage_ev0_scan.created_at >= %(start_date)s " in join
            or "AND usage_ev0_scan.created_at >= fromUnixTimestamp64Micro(%(start_date_exact_us)s, 'UTC') "
            in join
        )
        assert "usage_ev0_scan.created_at <" not in join
        assert (
            "ORDER BY usage_ev0_scan._peerdb_version DESC "
            "LIMIT 1 BY usage_ev0_scan.id) AS usage_ev0_latest "
        ) in join
        assert "WHERE usage_ev0_latest._peerdb_is_deleted = 0 " in join
        assert join.endswith("AND ev0.deleted = 0")
        assert params["workspace_id"] == workspace_id
        assert params["organization_id"] == org_id
        assert "start_date" in params

        join, params = _breakdown_join({"organization_id": org_id})
        assert project_and_trace in join
        assert "AND ev0.organization_id = toUUID(%(organization_id)s) " in join
        assert "ev0.workspace_id" not in join
        assert "usage_ev0_scan.organization_id = toUUID(%(organization_id)s) " in join
        assert "usage_ev0_scan.workspace_id =" not in join
        assert "FROM usage_apicalllog AS usage_ev0_scan PREWHERE " in join
        assert "usage_apicalllog AS usage_ev0_scan FINAL" not in join
        assert (
            "AND usage_ev0_scan.created_at >= %(start_date)s " in join
            or "AND usage_ev0_scan.created_at >= fromUnixTimestamp64Micro(%(start_date_exact_us)s, 'UTC') "
            in join
        )
        assert "usage_ev0_scan.created_at <" not in join
        assert (
            "ORDER BY usage_ev0_scan._peerdb_version DESC "
            "LIMIT 1 BY usage_ev0_scan.id) AS usage_ev0_latest "
        ) in join
        assert "WHERE usage_ev0_latest._peerdb_is_deleted = 0 " in join
        assert join.endswith("AND ev0.deleted = 0")
        assert params["organization_id"] == org_id
        assert "start_date" in params

    def test_eval_metric_breakdown_join_reads_project_from_eval_config_sql(self):
        """SQL shape only: the eval side of the join names its project with the
        eval usage project expression over its own config, and does not look
        the trace up in the trace table. The real-ClickHouse test
        ``test_eval_metric_breakdown_join_matches_spans_by_recorded_project``
        runs this join over stored rows.
        """
        from model_hub.selectors.eval_usage import _SOURCE_PROJECT_EXPR

        eval_id = str(uuid.uuid4())
        dashboard_project = str(uuid.uuid4())
        builder = DashboardQueryBuilder(
            {
                "project_ids": [dashboard_project],
                "organization_id": str(uuid.uuid4()),
                "workspace_id": str(uuid.uuid4()),
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [],
                "breakdowns": [
                    {
                        "name": "choice_eval",
                        "type": "eval_metric",
                        "config_id": eval_id,
                        "output_type": "CHOICE",
                    }
                ],
            }
        )
        params = {}
        join = builder._resolve_all_breakdowns(params)[0]["join"]

        # The eval row's project is the project_id recorded in its config, read
        # with the eval usage expression (including its guard) and converted
        # with toUUIDOrZero.
        assert (
            f"toUUIDOrZero({_SOURCE_PROJECT_EXPR}) AS eval_project_id "
            "FROM usage_apicalllog AS usage_ev0_scan PREWHERE "
        ) in join
        assert "usage_apicalllog AS usage_ev0_scan FINAL" not in join
        assert (
            "AND usage_ev0_latest.eval_project_id != "
            "toUUID('00000000-0000-0000-0000-000000000000')" in join
        )
        assert (
            " AS ev0 ON ev0.eval_project_id = s.project_id "
            "AND ev0.eval_trace_id = s.trace_id "
        ) in join
        # The trace table maps a trace id to a project within the requested
        # projects, so it is not used to name the eval row's project.
        assert "FROM traces" not in join
        assert "trace_dict" not in join
        assert "project_ids" not in join
        assert dashboard_project not in params.values()
        assert params["_ev_bd_cfg_0"] == eval_id

    @pytest.mark.integration
    def test_eval_metric_breakdown_join_matches_spans_by_recorded_project(
        self, isolated_eval_usage_analytics
    ):
        """Runs the builder's eval breakdown join on ClickHouse over stored
        usage rows that share one trace id across two projects.

        Each row joins to the span of the project its config recorded, in
        either config encoding. A row whose config names no project, an empty
        or malformed one, another trace, or no trace joins to no span.
        """
        ch = isolated_eval_usage_analytics
        organization_id = str(uuid.uuid4())
        workspace_id = str(uuid.uuid4())
        template_id = str(uuid.uuid4())
        dashboard_project = str(uuid.uuid4())
        other_project = str(uuid.uuid4())
        trace_id = str(uuid.uuid4())
        other_trace_id = str(uuid.uuid4())

        def object_config(**fields):
            return json.dumps({"output": {"output": "Passed"}, **fields})

        def double_encoded_config(**fields):
            return json.dumps(object_config(**fields))

        # A JSON object whose project key is written with a \u escape.
        escaped_key_config = (
            '{"output": {"output": "Passed"}, "trace_id": "'
            + trace_id
            + '", "\\u0070roject_id": "'
            + dashboard_project
            + '"}'
        )
        assert json.loads(escaped_key_config)["project_id"] == dashboard_project

        rows = [
            (
                "object config, dashboard project",
                object_config(trace_id=trace_id, project_id=dashboard_project),
            ),
            (
                "double-encoded config, dashboard project",
                double_encoded_config(trace_id=trace_id, project_id=dashboard_project),
            ),
            ("escaped project_id key, dashboard project", escaped_key_config),
            (
                "object config, other project",
                object_config(trace_id=trace_id, project_id=other_project),
            ),
            (
                "double-encoded config, other project",
                double_encoded_config(trace_id=trace_id, project_id=other_project),
            ),
            ("no project_id key", object_config(trace_id=trace_id)),
            ("empty project_id", object_config(trace_id=trace_id, project_id="")),
            (
                "malformed project_id",
                object_config(trace_id=trace_id, project_id="not-a-uuid"),
            ),
            (
                "other trace, dashboard project",
                object_config(trace_id=other_trace_id, project_id=dashboard_project),
            ),
            (
                "no trace_id, dashboard project",
                object_config(project_id=dashboard_project),
            ),
        ]
        case_by_row_id = {}
        for row_id, (case, config) in enumerate(rows, start=1):
            case_by_row_id[row_id] = case
            ch.ch_client.execute(
                f"INSERT INTO {ch.usage_table} "
                "(id, log_id, organization_id, workspace_id, status, config, "
                "source, source_id, created_at, updated_at, _peerdb_synced_at, "
                "_peerdb_is_deleted, _peerdb_version) "
                "SELECT %(row_id)s, generateUUIDv4(), toUUID(%(organization_id)s), "
                "toUUID(%(workspace_id)s), 'success', %(config)s, 'tracer', "
                "%(template_id)s, now64(6), now64(6), now64(6), 0, 1",
                {
                    "row_id": row_id,
                    "organization_id": organization_id,
                    "workspace_id": workspace_id,
                    "config": config,
                    "template_id": template_id,
                },
            )

        builder = DashboardQueryBuilder(
            {
                "project_ids": [dashboard_project, other_project],
                "organization_id": organization_id,
                "workspace_id": workspace_id,
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [],
                "breakdowns": [
                    {
                        "name": "choice_eval",
                        "type": "eval_metric",
                        "config_id": template_id,
                        "output_type": "CHOICE",
                    }
                ],
            }
        )
        params = {}
        join = builder._resolve_all_breakdowns(params)[0]["join"]
        params.update(
            {
                "span_project_dashboard": dashboard_project,
                "span_project_other": other_project,
                "span_trace_id": trace_id,
            }
        )
        # One span per project, both on the shared trace id, typed like the
        # spans table (project_id UUID, trace_id String).
        sql = (
            "SELECT toString(s.project_id) AS span_project_id, "
            "ev0.id AS eval_row_id "
            "FROM (SELECT toUUID(%(span_project_dashboard)s) AS project_id, "
            "toString(%(span_trace_id)s) AS trace_id "
            "UNION ALL SELECT toUUID(%(span_project_other)s) AS project_id, "
            "toString(%(span_trace_id)s) AS trace_id) AS s "
            f"{join} "
            "WHERE ev0.id != 0"
        )
        result = ch.execute_ch_query(sql, params)

        span_name = {dashboard_project: "dashboard", other_project: "other"}
        matched = sorted(
            (span_name[row["span_project_id"]], case_by_row_id[row["eval_row_id"]])
            for row in result.data
        )
        assert matched == [
            ("dashboard", "double-encoded config, dashboard project"),
            ("dashboard", "escaped project_id key, dashboard project"),
            ("dashboard", "object config, dashboard project"),
            ("other", "double-encoded config, other project"),
            ("other", "object config, other project"),
        ]

    @pytest.mark.parametrize("output_type", ["PASS_FAIL", "CHOICE", "SCORE"])
    def test_eval_metric_breakdown_label_reads_not_set_without_a_matched_row_sql(
        self, output_type
    ):
        """SQL shape only: the label reads "(not set)" when the span has no
        matched eval row. ClickHouse fills an unmatched LEFT JOIN row with
        column defaults (id 0), so the label checks the constant
        ``eval_matched`` marker the eval rows carry, not ``id IS NULL``. The
        real-ClickHouse test
        ``test_eval_metric_breakdown_label_is_not_set_for_unmatched_spans``
        runs these labels over stored rows.
        """
        builder = DashboardQueryBuilder(
            {
                "project_ids": [str(uuid.uuid4())],
                "organization_id": str(uuid.uuid4()),
                "workspace_id": str(uuid.uuid4()),
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [],
                "breakdowns": [
                    {
                        "name": "labelled_eval",
                        "type": "eval_metric",
                        "config_id": str(uuid.uuid4()),
                        "output_type": output_type,
                    }
                ],
            }
        )
        params = {}
        [info] = builder._resolve_all_breakdowns(params)

        assert info["expr"].startswith(
            "if(ifNull(ev0.eval_matched, 0) = 0, '(not set)', "
        )
        assert "ev0.id IS NULL" not in info["expr"]
        assert "toUInt8(1) AS eval_matched, usage_ev0_latest.* " in info["join"]
        assert "FROM usage_apicalllog AS usage_ev0_scan PREWHERE " in info["join"]
        assert "usage_apicalllog AS usage_ev0_scan FINAL" not in info["join"]

    @pytest.mark.integration
    def test_eval_metric_breakdown_label_is_not_set_for_unmatched_spans(
        self, isolated_eval_usage_analytics
    ):
        """Runs the builder's eval breakdown label and join on ClickHouse.

        One stored eval row ran on the dashboard project's trace. The span on
        that trace reads the row's label; a span of another project on the same
        trace id, and a span of the same project on another trace, read
        "(not set)" for every output type, not the label of a default-filled
        row ("Failed", "0" or "").
        """
        ch = isolated_eval_usage_analytics
        organization_id = str(uuid.uuid4())
        workspace_id = str(uuid.uuid4())
        template_id = str(uuid.uuid4())
        dashboard_project = str(uuid.uuid4())
        other_project = str(uuid.uuid4())
        trace_id = str(uuid.uuid4())
        other_trace_id = str(uuid.uuid4())

        ch.ch_client.execute(
            f"INSERT INTO {ch.usage_table} "
            "(id, log_id, organization_id, workspace_id, status, config, "
            "source, source_id, created_at, updated_at, _peerdb_synced_at, "
            "_peerdb_is_deleted, _peerdb_version) "
            "SELECT 1, generateUUIDv4(), toUUID(%(organization_id)s), "
            "toUUID(%(workspace_id)s), 'success', %(config)s, 'tracer', "
            "%(template_id)s, now64(6), now64(6), now64(6), 0, 1",
            {
                "organization_id": organization_id,
                "workspace_id": workspace_id,
                "config": json.dumps(
                    {
                        "output": {"output": "Passed"},
                        "trace_id": trace_id,
                        "project_id": dashboard_project,
                    }
                ),
                "template_id": template_id,
            },
        )

        labels_by_output_type = {}
        for output_type in ("PASS_FAIL", "CHOICE", "SCORE"):
            builder = DashboardQueryBuilder(
                {
                    "project_ids": [dashboard_project, other_project],
                    "organization_id": organization_id,
                    "workspace_id": workspace_id,
                    "granularity": "day",
                    "time_range": {"preset": "7D"},
                    "metrics": [],
                    "breakdowns": [
                        {
                            "name": "labelled_eval",
                            "type": "eval_metric",
                            "config_id": template_id,
                            "output_type": output_type,
                        }
                    ],
                }
            )
            params = {}
            [info] = builder._resolve_all_breakdowns(params)
            params.update(
                {
                    "span_project_dashboard": dashboard_project,
                    "span_project_other": other_project,
                    "span_trace_id": trace_id,
                    "span_other_trace_id": other_trace_id,
                }
            )
            # Three spans typed like the spans table (project_id UUID,
            # trace_id String); only the first matches the stored eval row.
            sql = (
                "SELECT s.span_name AS span_name, "
                f"{info['expr']} AS label "
                "FROM (SELECT 'matched' AS span_name, "
                "toUUID(%(span_project_dashboard)s) AS project_id, "
                "toString(%(span_trace_id)s) AS trace_id "
                "UNION ALL SELECT 'other project' AS span_name, "
                "toUUID(%(span_project_other)s) AS project_id, "
                "toString(%(span_trace_id)s) AS trace_id "
                "UNION ALL SELECT 'other trace' AS span_name, "
                "toUUID(%(span_project_dashboard)s) AS project_id, "
                "toString(%(span_other_trace_id)s) AS trace_id) AS s "
                f"{info['join']}"
            )
            result = ch.execute_ch_query(sql, params)
            labels_by_output_type[output_type] = {
                row["span_name"]: row["label"] for row in result.data
            }

        for output_type, labels in labels_by_output_type.items():
            assert set(labels) == {"matched", "other project", "other trace"}
            assert labels["other project"] == "(not set)", output_type
            assert labels["other trace"] == "(not set)", output_type
            assert labels["matched"] != "(not set)", output_type
        assert labels_by_output_type["PASS_FAIL"]["matched"] in {"Passed", "Failed"}

    @pytest.mark.integration
    def test_eval_metric_breakdown_keeps_eval_written_after_window_end(
        self, isolated_eval_usage_analytics
    ):
        """An eval written after the span window closes still labels its span.

        For breakdowns the outer query filters spans to the requested window and
        the eval row only supplies the label. Evals finish after their spans
        (for example, on the ``yesterday`` preset, past custom ranges, or later
        eval runs over older traces), so the eval breakdown subquery keeps the
        ``created_at >= start_date`` lower bound without a ``created_at < end_date``
        upper bound.
        """
        ch = isolated_eval_usage_analytics
        organization_id = str(uuid.uuid4())
        workspace_id = str(uuid.uuid4())
        template_id = str(uuid.uuid4())
        project_id = str(uuid.uuid4())
        trace_id = str(uuid.uuid4())

        ch.ch_client.execute(
            f"INSERT INTO {ch.usage_table} "
            "(id, log_id, organization_id, workspace_id, status, config, "
            "source, source_id, created_at, updated_at, _peerdb_synced_at, "
            "_peerdb_is_deleted, _peerdb_version) "
            "SELECT 1, generateUUIDv4(), toUUID(%(organization_id)s), "
            "toUUID(%(workspace_id)s), 'success', %(config)s, 'tracer', "
            "%(template_id)s, now64(6), now64(6), now64(6), 0, 1",
            {
                "organization_id": organization_id,
                "workspace_id": workspace_id,
                "config": json.dumps(
                    {
                        "output": {"output": "Passed"},
                        "trace_id": trace_id,
                        "project_id": project_id,
                    }
                ),
                "template_id": template_id,
            },
        )

        builder = DashboardQueryBuilder(
            {
                "project_ids": [project_id],
                "organization_id": organization_id,
                "workspace_id": workspace_id,
                "granularity": "day",
                "time_range": {"preset": "yesterday"},
                "metrics": [],
                "breakdowns": [
                    {
                        "name": "labelled_eval",
                        "type": "eval_metric",
                        "config_id": template_id,
                        "output_type": "PASS_FAIL",
                    }
                ],
            }
        )
        params = {}
        [info] = builder._resolve_all_breakdowns(params)
        params.update({"span_project_id": project_id, "span_trace_id": trace_id})
        sql = (
            f"SELECT {info['expr']} AS label "
            "FROM (SELECT toUUID(%(span_project_id)s) AS project_id, "
            "toString(%(span_trace_id)s) AS trace_id) AS s "
            f"{info['join']}"
        )
        result = ch.execute_ch_query(sql, params)
        assert [row["label"] for row in result.data] == ["Passed"]

    def test_eval_metric_combines_project_and_dataset_breakdowns(self):
        config = {
            "project_ids": ["proj1"],
            "organization_id": str(uuid.uuid4()),
            "workspace_id": str(uuid.uuid4()),
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e2",
                    "name": "conversation_hallucination",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "aggregation": "count",
                }
            ],
            "breakdowns": [
                {"name": "project", "type": "system_metric"},
                {"name": "dataset", "type": "system_metric"},
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "concat(" in sql
        assert "' / '" in sql
        assert " AS breakdown_value" in sql
        assert sql.count(" AS breakdown_value") == 1
        assert "e.eval_project_id" in sql
        assert "trace_dict" not in sql
        assert "e.eval_dataset_id" in sql

    def test_eval_metric_dedups_versions_and_reruns_in_the_requested_workspace(self):
        """Collapse physical versions, then the latest trace attempt."""
        config = {
            "project_ids": ["proj1"],
            "workspace_id": str(uuid.uuid4()),
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e_dedup",
                    "name": "conversation_hallucination",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "aggregation": "count",
                }
            ],
        }
        for builder_cls in (DashboardQueryBuilder, DashboardQueryBuilderV2):
            sql, _, _ = builder_cls(config).build_all_queries()[0]
            assert "usage_apicalllog AS usage_main_scan" in sql
            assert "usage_main_scan.*" not in sql
            assert "usage_main_scan.eval_trace_id" in sql
            assert "usage_main_scan.eval_score" in sql
            assert "usage_apicalllog AS e FINAL" not in sql
            assert "ORDER BY usage_main_scan._peerdb_version DESC" in sql
            assert "LIMIT 1 BY organization_id, source_id, created_at, id" in sql
            assert "usage_main_latest._peerdb_is_deleted = 0" in sql
            assert "usage_main_latest.deleted = 0" in sql
            compact_sql = " ".join(sql.split())
            assert (
                "argMax(trace_project_scan.project_id, trace_project_scan._version) "
                "AS owner_project_id" in sql
            )
            assert (
                "ORDER BY usage_main_latest.created_at DESC, usage_main_latest.id DESC "
                "LIMIT 1 BY toStartOfDay(usage_main_latest.created_at), "
                "visible_trace.owner_project_id, if(" in compact_sql
            )
            assert "SELECT usage_main_latest.* FROM (" in compact_sql
            assert "concat('row:', toString(usage_main_latest.id))" in sql
            assert "concat('trace:', usage_main_latest.eval_trace_id)" in sql
            for alias in ("usage_main_witness", "usage_main_latest"):
                assert f"{alias}.workspace_id = toUUID(%(workspace_id)s)" in sql
            assert "usage_main_scan.workspace_id =" not in sql

    def test_eval_metric_scopes_trace_attached_rows_to_selected_projects(self):
        """Workspace scope alone must not mix sibling-project trace evals.

        Visibility is checked without rereading the usage slice or assigning
        a project to a row that recorded none.
        """
        from model_hub.selectors.eval_usage import _SOURCE_PROJECT_EXPR

        project_id = str(uuid.uuid4())
        config = {
            "project_ids": [project_id],
            "workspace_id": str(uuid.uuid4()),
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e_project_scope",
                    "name": "conversation_hallucination",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "aggregation": "count",
                }
            ],
        }

        for builder_cls in (DashboardQueryBuilder, DashboardQueryBuilderV2):
            sql, params, _ = builder_cls(config).build_all_queries()[0]
            compact_sql = " ".join(sql.split())
            assert "trace_dict" not in compact_sql
            assert "FROM traces" in compact_sql
            assert (
                "PREWHERE trace_project_scan.project_id IN %(project_ids)s"
                in compact_sql
            )
            assert "AS bounded_trace_candidates" not in compact_sql
            assert "usage_trace_candidate" not in compact_sql
            # Workspace witnesses and their versions serve the primary election.
            assert compact_sql.count("FROM usage_apicalllog AS") == 2
            assert f"toUUIDOrZero({_SOURCE_PROJECT_EXPR}) AS eval_project_id" in sql
            assert (
                "ON visible_trace.recorded_project_id = usage_main_latest.eval_project_id "
                "AND visible_trace.trace_id = toUUIDOrZero(usage_main_latest.eval_trace_id)"
                in compact_sql
            )
            assert "(trace_project_scan.project_id, trace_project_scan.id)" in sql
            assert "uniqExact(trace_project_scan.project_id) = 1" in sql
            assert (
                "argMax(trace_project_scan.is_deleted, trace_project_scan._version) = 0"
                in sql
            )
            assert "IN %(project_ids)s" in compact_sql
            assert params["project_ids"] == [project_id]
            assert (
                "usage_main_latest.eval_trace_id = '' OR "
                "ifNull(visible_trace.matched, 0) = 1" in compact_sql
            )
            assert compact_sql.count("FROM traces AS trace_project_scan") == 1

    def test_eval_metric_breakdown_buckets_all_eval_sources(self):
        config = {
            "project_ids": ["proj1"],
            "organization_id": str(uuid.uuid4()),
            "workspace_id": str(uuid.uuid4()),
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e2",
                    "name": "conversation_hallucination",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "aggregation": "count",
                }
            ],
            "breakdowns": [
                {"name": "project", "type": "system_metric"},
                {"name": "dataset", "type": "system_metric"},
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        for source in (
            "feedback",
            "tracer_composite",
            "prompt_template",
            "simulate",
            "simulate_tool_evaluation",
            "voice_call",
            "text_call",
            "composite_eval",
            "composite_eval_adhoc",
            "composite_eval_dataset",
        ):
            assert f"e.source = '{source}'" in sql
        assert "'(simulation)'" in sql

    def test_eval_metric_project_breakdown_falls_through_to_source_bucket_labels(
        self,
    ):
        """When the project breakdown can't resolve a project (playground /
        dataset / SDK rows have no trace and can't feed ``trace_dict``), the
        fallback must dispatch on ``e.source`` and surface user-facing bucket
        labels — not lump everything under ``(no project)``.
        """
        config = {
            "project_ids": ["proj1"],
            "workspace_id": str(uuid.uuid4()),
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e_src",
                    "name": "conversation_hallucination",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "aggregation": "count",
                }
            ],
            "breakdowns": [{"name": "project", "type": "system_metric"}],
        }
        for builder_cls in (DashboardQueryBuilder, DashboardQueryBuilderV2):
            sql, _, _ = builder_cls(config).build_all_queries()[0]
            # Direct-write trace resolution branch is still tried first.
            assert "e.eval_project_id" in sql
            assert "trace_dict" not in sql
            # Fallback dispatches on eval source with human-readable labels.
            assert "e.source = 'eval_playground'" in sql
            assert "'(playground)'" in sql
            assert "e.source = 'dataset_evaluation'" in sql
            assert "'(dataset)'" in sql
            assert "e.source = 'standalone_v2'" in sql
            assert "'(sdk)'" in sql
            # The excluded-self rule keeps 'tracer' out of the project fallback.
            assert "e.source = 'tracer'" not in sql

    def test_system_metric_sum_aggregation(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "cost",
                    "name": "cost",
                    "type": "system_metric",
                    "aggregation": "sum",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "sum(cost)" in sql

    def test_system_metric_median_aggregation(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "median",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "quantileExact(0.5)(latency_ms)" in sql

    def test_system_metric_count_distinct_aggregation(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "model",
                    "name": "model",
                    "type": "system_metric",
                    "aggregation": "count_distinct",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "uniqExact(model)" in sql

    def test_project_metric_count_uses_distinct_projects(self):
        config = {
            "project_ids": ["proj1", "proj2"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "project",
                    "name": "project",
                    "type": "system_metric",
                    "aggregation": "count",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "uniqExact(project_id)" in sql

    def test_user_count_forces_uniq_on_resolved_user_dict_regardless_of_agg(
        self,
    ):
        """Even when the user picks ``count`` (or ``sum``, ``avg``), an
        identity metric like ``user_count`` must run distinct-count on the
        resolved user id — not row count of the containing table.
        """
        for agg in ("count", "avg", "sum"):
            config = {
                "project_ids": ["proj1"],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "user_count",
                        "name": "user_count",
                        "type": "system_metric",
                        "aggregation": agg,
                    }
                ],
            }
            sql, _, _ = DashboardQueryBuilder(config).build_all_queries()[0]
            assert "uniqExact(" in sql
            assert "end_users_dict" in sql
            # row-count fallbacks should never win here
            assert "count(*)" not in sql

    def test_latency_metric_uses_root_spans_only(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "min",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "(parent_span_id IS NULL OR parent_span_id = '')" in sql

    def test_eval_metric_pass_rate_aggregation(self):
        config = {
            "project_ids": ["proj1"],
            "organization_id": str(uuid.uuid4()),
            "workspace_id": str(uuid.uuid4()),
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e_pass_rate",
                    "name": "accuracy",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "output_type": "PASS_FAIL",
                    "aggregation": "pass_rate",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "countIf(" in sql
        assert "/ nullIf(count(), 0)" in sql

    def test_eval_metric_fail_count_aggregation(self):
        config = {
            "project_ids": ["proj1"],
            "organization_id": str(uuid.uuid4()),
            "workspace_id": str(uuid.uuid4()),
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "e_fail_count",
                    "name": "accuracy",
                    "type": "eval_metric",
                    "config_id": str(uuid.uuid4()),
                    "output_type": "PASS_FAIL",
                    "aggregation": "fail_count",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "countIf(" in sql
        assert "AS value" in sql

    def test_annotation_metric_query(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": "a1",
                    "name": "quality",
                    "type": "annotation_metric",
                    "label_id": str(uuid.uuid4()),
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        assert "model_hub_score" in sql
        assert "JSONExtract(a.value, 'value', 'Nullable(Float64)')" in sql
        assert params["annotation_label_id"]

    def test_annotation_star_metric_uses_rating_value(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": "a_star",
                    "name": "quality_star",
                    "type": "annotation_metric",
                    "label_id": str(uuid.uuid4()),
                    "aggregation": "avg",
                    "output_type": "star",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "model_hub_score" in sql
        assert "JSONExtract(a.value, 'rating', 'Nullable(Float64)')" in sql

    def test_custom_attribute_query(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "c1",
                    "name": "my_metric",
                    "type": "custom_attribute",
                    "attribute_key": "custom.score",
                    "attribute_type": "number",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        assert "span_attr_num" in sql
        assert "span_attr_num[%(custom_metric_attr_key)s]" in sql
        assert "mapContains(span_attr_num, %(custom_metric_attr_key)s)" in sql
        assert params["custom_metric_attr_key"] == "custom.score"

    def test_v2_string_attribute_metric_uses_map_key_bloom_predicate(self):
        config = {
            "project_ids": ["00000000-0000-4000-8000-000000000001"],
            "allow_sampled": True,
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "final_status",
                    "name": "final_status",
                    "type": "custom_attribute",
                    "attribute_key": "final_status",
                    "attribute_type": "string",
                    "aggregation": "count_distinct",
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "uniqExact(attrs_string[%(custom_metric_attr_key)s])" in sql
        assert "mapContains(attrs_string, %(custom_metric_attr_key)s)" in sql
        assert params["custom_metric_attr_key"] == "final_status"
        assert "span_attr_str" not in sql

    @pytest.mark.parametrize(
        "attribute_key",
        [
            "span_attr_str",
            "span_attr_num",
            "span_attr_bool",
            "prefix.span_attr_str",
            "span_attr_num.suffix",
            "prefix.span_attr_bool.suffix",
        ],
    )
    def test_v2_custom_metric_alias_like_key_is_bound_as_data(self, attribute_key):
        config = {
            "project_ids": ["00000000-0000-4000-8000-000000000001"],
            "allow_sampled": True,
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": attribute_key,
                    "name": attribute_key,
                    "type": "custom_attribute",
                    "attribute_key": attribute_key,
                    "attribute_type": "string",
                    "aggregation": "count_distinct",
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "attrs_string[%(custom_metric_attr_key)s]" in sql
        assert "mapContains(attrs_string, %(custom_metric_attr_key)s)" in sql
        assert params["custom_metric_attr_key"] == attribute_key
        assert attribute_key not in sql

    def test_multiple_metrics(self, sample_query_config):
        sample_query_config["metrics"].append(
            {
                "id": "cost",
                "name": "cost",
                "type": "system_metric",
                "aggregation": "sum",
            }
        )
        builder = DashboardQueryBuilder(sample_query_config)
        queries = builder.build_all_queries()
        assert len(queries) == 2

    def test_breakdown_system(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "breakdowns": [{"type": "system_metric", "name": "model"}],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "breakdown_value" in sql
        assert "model" in sql

    def test_breakdown_custom_attribute(self):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "breakdowns": [
                {"type": "custom_attribute", "name": "env", "attribute_type": "string"}
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        assert "span_attr_str" in sql
        assert "breakdown_value" in sql
        assert "mapContains(span_attr_str, %(_custom_bd_key_0)s)" in sql
        assert params["_custom_bd_key_0"] == "env"

    def test_v2_custom_attribute_breakdown_uses_map_key_bloom_predicate(self):
        config = {
            "project_ids": ["00000000-0000-4000-8000-000000000001"],
            "allow_sampled": True,
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "breakdowns": [
                {
                    "type": "custom_attribute",
                    "name": "final_status",
                    "attribute_type": "string",
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "attrs_string[%(_custom_bd_key_0)s] AS breakdown_value" in sql
        assert "mapContains(attrs_string, %(_custom_bd_key_0)s)" in sql
        assert params["_custom_bd_key_0"] == "final_status"
        assert "span_attr_str" not in sql

    @pytest.mark.parametrize(
        "attribute_key",
        [
            "span_attr_str",
            "span_attr_num",
            "span_attr_bool",
            "prefix.span_attr_str",
            "span_attr_num.suffix",
            "prefix.span_attr_bool.suffix",
        ],
    )
    def test_annotation_join_custom_breakdown_alias_like_key_is_bound_as_data(
        self, attribute_key
    ):
        label_id = "00000000-0000-4000-8000-000000000077"
        config = {
            "project_ids": ["00000000-0000-4000-8000-000000000001"],
            "allow_sampled": True,
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "breakdowns": [
                {
                    "type": "annotation_metric",
                    "name": label_id,
                    "label_id": label_id,
                    "output_type": "thumbs_up_down",
                },
                {
                    "type": "custom_attribute",
                    "name": attribute_key,
                    "attribute_type": "string",
                },
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "FROM model_hub_score AS ann0_score" in sql
        assert "ann0.project_id = s.project_id AND ann0.trace_id = s.trace_id" in sql
        assert "attrs_string[%(_custom_bd_key_0)s]" in sql
        assert "mapContains(attrs_string, %(_custom_bd_key_0)s)" in sql
        assert params["_custom_bd_key_0"] == attribute_key
        assert attribute_key not in sql


class TestDashboardQueryBuilderTimeRanges:
    def test_preset_7d(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        start, end = builder.parse_time_range()
        assert (end - start).days <= 7

    def test_preset_today(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "hour",
            "time_range": {"preset": "today"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        start, end = builder.parse_time_range()
        assert start.hour == 0 and start.minute == 0

    def test_preset_yesterday(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "hour",
            "time_range": {"preset": "yesterday"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        start, end = builder.parse_time_range()
        assert start.date() == (datetime.utcnow() - timedelta(days=1)).date()

    def test_custom_time_range(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-31T23:59:59",
            },
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        start, end = builder.parse_time_range()
        assert start.year == 2025 and start.month == 1 and start.day == 1

    def test_all_granularities(self):
        for gran in ("minute", "hour", "day", "week", "month", "year"):
            config = {
                "project_ids": ["p1"],
                "granularity": gran,
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
            }
            builder = DashboardQueryBuilder(config)
            queries = builder.build_all_queries()
            assert len(queries) == 1


class TestDashboardQueryBuilderFilters:
    def test_global_system_filter(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "cost",
                    "operator": "greater_than",
                    "value": 0.01,
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        assert "cost" in sql
        assert any("val" in k for k in params)

    @staticmethod
    def _ttft_config(aggregation="avg", metric_filters=None):
        return {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "time_to_first_token",
                    "name": "time_to_first_token",
                    "type": "system_metric",
                    "aggregation": aggregation,
                    "filters": metric_filters or [],
                }
            ],
        }

    @pytest.mark.parametrize(
        "builder_cls, num_map, str_map",
        [
            (DashboardQueryBuilder, "span_attr_num", "span_attr_str"),
            (DashboardQueryBuilderV2, "attrs_number", "attrs_string"),
        ],
    )
    def test_ttft_metric_skips_spans_without_ttft_and_reads_seconds_as_ms(
        self, builder_cls, num_map, str_map
    ):
        sql, _, _ = builder_cls(self._ttft_config()).build_all_queries()[0]

        assert f"mapContains({num_map}, 'gen_ai.server.time_to_first_token')" in sql
        assert f"{str_map}['traceai.timing.server_ttft.unit'] = 's'" in sql
        assert f"{num_map}['gen_ai.server.time_to_first_token'] * 1000" in sql

    @pytest.mark.parametrize(
        "builder_cls", [DashboardQueryBuilder, DashboardQueryBuilderV2]
    )
    def test_ttft_count_counts_only_spans_with_ttft(self, builder_cls):
        sql, _, _ = builder_cls(self._ttft_config("count")).build_all_queries()[0]

        assert "isNotNull(if(mapContains(" in sql
        assert "parent_span_id IS NULL OR parent_span_id = ''" not in sql

    @pytest.mark.parametrize(
        "operator, null_test", [("is_set", "IS NOT NULL"), ("is_not_set", "IS NULL")]
    )
    def test_ttft_presence_filter_tests_null_not_empty_string(
        self, operator, null_test
    ):
        config = self._ttft_config(
            metric_filters=[
                {
                    "metric_type": "system_metric",
                    "metric_name": "time_to_first_token",
                    "operator": operator,
                }
            ]
        )
        sql, _, _ = DashboardQueryBuilder(config).build_all_queries()[0]

        assert f", null) {null_test}" in sql
        assert ", null) != ''" not in sql
        assert ", null) = ''" not in sql

    def test_ttft_negated_range_filter_leaves_spans_without_ttft_out(self):
        config = self._ttft_config(
            metric_filters=[
                {
                    "metric_type": "system_metric",
                    "metric_name": "time_to_first_token",
                    "operator": "not_between",
                    "value": [0, 500],
                }
            ]
        )
        sql, _, _ = DashboardQueryBuilder(config).build_all_queries()[0]

        # NULL NOT BETWEEN a AND b is NULL, so a span without TTFT stays out.
        assert ", null) NOT BETWEEN %(" in sql
        assert "ifNull(if(mapContains(" not in sql

    def test_custom_attr_key_is_bound_as_data(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "m",
                    "name": "injected",
                    "type": "custom_attribute",
                    "attribute_key": "key'] OR 1=1 --",
                    "attribute_type": "number",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        sql, params, _ = builder.build_all_queries()[0]
        key = config["metrics"][0]["attribute_key"]
        assert params["custom_metric_attr_key"] == key
        assert params["project_ids"] == config["project_ids"]
        assert key not in sql
        assert "span_attr_num[%(custom_metric_attr_key)s]" in sql
        literal = finalize_query("%(key)s", {"key": key})
        assert f"span_attr_num[{literal}]" in finalize_query(sql, params)

    def test_unknown_metric_type_raises(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {"id": "x", "name": "x", "type": "unknown_type", "aggregation": "avg"}
            ],
        }
        builder = DashboardQueryBuilder(config)
        with pytest.raises(ValueError, match="Unknown metric type"):
            builder.build_all_queries()


class TestDashboardQueryBuilderFormatResults:
    def test_format_empty_results(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-03T23:59:59",
            },
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        result = builder.format_results(
            [({"id": "latency", "name": "latency", "aggregation": "avg"}, [])]
        )
        assert "metrics" in result
        assert len(result["metrics"]) == 1
        series = result["metrics"][0]["series"]
        assert len(series) == 1
        assert series[0]["name"] == "total"
        # All buckets filled with null (Jan 1, 2, 3)
        assert len(series[0]["data"]) == 3
        assert all(d["value"] is None for d in series[0]["data"])

    def test_format_with_data(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-04T23:59:59",
            },
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        result = builder.format_results(
            [
                (
                    {"id": "latency", "name": "latency", "aggregation": "avg"},
                    [
                        {"time_bucket": datetime(2025, 1, 1), "value": 123.456789},
                        {"time_bucket": datetime(2025, 1, 2), "value": 200.1},
                    ],
                )
            ]
        )
        metrics = result["metrics"]
        assert len(metrics) == 1
        series = metrics[0]["series"]
        assert len(series) == 1
        assert series[0]["name"] == "total"
        # 4 day buckets (Jan 1-4), 2 with data + 2 filled with null
        assert len(series[0]["data"]) == 4
        non_null = [d for d in series[0]["data"] if d["value"] is not None]
        assert len(non_null) == 2
        assert metrics[0]["unit"] == "ms"

    def test_format_with_breakdown(self):
        config = {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-02T23:59:59",
            },
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "breakdowns": [{"type": "system_metric", "name": "model"}],
        }
        builder = DashboardQueryBuilder(config)
        result = builder.format_results(
            [
                (
                    {"id": "latency", "name": "latency", "aggregation": "avg"},
                    [
                        {
                            "time_bucket": datetime(2025, 1, 1),
                            "value": 100.0,
                            "breakdown_value": "gpt-4",
                        },
                        {
                            "time_bucket": datetime(2025, 1, 1),
                            "value": 200.0,
                            "breakdown_value": "gpt-3.5",
                        },
                    ],
                )
            ]
        )
        series = result["metrics"][0]["series"]
        assert len(series) == 2
        series_names = [s["name"] for s in series]
        assert "gpt-4" in series_names
        assert "gpt-3.5" in series_names

    def test_format_results_resolves_unit_by_id_when_name_is_display_label(self):
        """``get_metric_info`` sets ``name`` from ``display_name``, so a widget
        with ``display_name: "Cost"`` used to look up ``METRIC_UNITS["Cost"] →
        ""`` and drop the ``$`` prefix. The fallback must land on
        ``METRIC_UNITS[id]`` so the unit still resolves.
        """
        config = {
            "project_ids": ["p1"],
            "granularity": "day",
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-01T23:59:59",
            },
            "metrics": [
                {
                    "id": "cost",
                    "name": "cost",
                    "type": "system_metric",
                    "aggregation": "sum",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        result = builder.format_results(
            [
                (
                    # display_name-derived name; id is the canonical key.
                    {"id": "cost", "name": "Cost", "aggregation": "sum"},
                    [{"time_bucket": datetime(2025, 1, 1), "value": 15.63}],
                )
            ]
        )
        assert result["metrics"][0]["unit"] == "$"


# ===========================================================================
# Serializer Validation
# ===========================================================================


class TestSerializerValidation:
    def test_query_series_serializer_accepts_empty_breakdown_label(self):
        serializer = DashboardQuerySeriesSerializer(
            data={
                "name": "",
                "data": [{"timestamp": "2026-08-31T00:00:00Z", "value": 1.0}],
            }
        )

        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data == {
            "name": "",
            "data": [{"timestamp": "2026-08-31T00:00:00Z", "value": 1.0}],
        }

    def test_widget_serializer_width_too_large(self):
        data = {
            "name": "Test",
            "position": 0,
            "width": 20,
            "height": 4,
            "query_config": {},
            "chart_config": {},
        }
        serializer = DashboardWidgetSerializer(data=data)
        assert not serializer.is_valid()
        assert "width" in serializer.errors

    def test_widget_serializer_width_zero(self):
        data = {
            "name": "Test",
            "position": 0,
            "width": 0,
            "height": 4,
            "query_config": {},
            "chart_config": {},
        }
        serializer = DashboardWidgetSerializer(data=data)
        assert not serializer.is_valid()
        assert "width" in serializer.errors

    def test_widget_serializer_height_zero(self):
        data = {
            "name": "Test",
            "position": 0,
            "width": 6,
            "height": 0,
            "query_config": {},
            "chart_config": {},
        }
        serializer = DashboardWidgetSerializer(data=data)
        assert not serializer.is_valid()
        assert "height" in serializer.errors

    def test_widget_serializer_valid(self):
        data = {
            "name": "Test",
            "position": 0,
            "width": 6,
            "height": 4,
            "query_config": {"metrics": []},
            "chart_config": {"chart_type": "line"},
        }
        serializer = DashboardWidgetSerializer(data=data)
        assert serializer.is_valid(), serializer.errors

    def test_widget_serializer_query_config_must_be_dict(self):
        data = {
            "name": "Test",
            "position": 0,
            "width": 6,
            "height": 4,
            "query_config": "not a dict",
            "chart_config": {},
        }
        serializer = DashboardWidgetSerializer(data=data)
        assert not serializer.is_valid()
        assert "query_config" in serializer.errors

    def test_dashboard_create_serializer_strips_name(self):
        data = {"name": "  My Dashboard  ", "description": "test"}
        serializer = DashboardCreateUpdateSerializer(data=data)
        assert serializer.is_valid()
        assert serializer.validated_data["name"] == "My Dashboard"

    def test_dashboard_create_serializer_blank_name(self):
        data = {"name": "   ", "description": "test"}
        serializer = DashboardCreateUpdateSerializer(data=data)
        assert not serializer.is_valid()
        assert "name" in serializer.errors


# ===========================================================================
# Query Execution (mocked ClickHouse) via Dashboard query action
# ===========================================================================


class TestDashboardQueryExecution:
    def test_invalid_metric_combination_is_explicitly_degraded(self):
        builder = MagicMock()
        builder.metrics = [{"id": "unsupported", "name": "unsupported"}]
        builder.metric_info.return_value = {
            "id": "unsupported",
            "name": "unsupported",
        }
        builder.build_metric_query.side_effect = InvalidMetricCombinationError(
            "Unsupported filter combination"
        )

        results = DashboardViewSet._run_metric_queries(
            builder,
            "traces",
            MagicMock(),
        )

        metric_info, rows = results[0]
        assert rows == []
        assert metric_info["query_complete"] is False
        assert metric_info["query_status"] == "degraded"
        assert metric_info["query_error_code"] == "query_failed"
        assert metric_info["error"] == "Unsupported filter combination"

    def test_metric_read_budget_degrades_only_the_affected_metric(self):
        builder = MagicMock()
        builder.metrics = [
            {"id": "slow", "name": "slow"},
            {"id": "healthy", "name": "healthy"},
        ]
        builder.metric_info.side_effect = lambda metric: dict(metric)
        builder.build_metric_query.side_effect = lambda metric: (
            f"SELECT '{metric['id']}'",
            {},
        )

        def fetch_rows(sql, _params):
            if "slow" in sql:
                raise ReadDeadlineExceeded("deadline")
            return [{"time_bucket": "2026-08-01T00:00:00", "value": 1}]

        results = DashboardViewSet._run_metric_queries(
            builder,
            "traces",
            fetch_rows,
        )

        slow_info, slow_rows = results[0]
        healthy_info, healthy_rows = results[1]
        assert slow_rows == []
        assert slow_info["query_complete"] is False
        assert slow_info["query_status"] == "degraded"
        assert slow_info["query_error_code"] == "read_budget_exceeded"
        assert "deadline" not in slow_info["error"]
        assert healthy_info["id"] == "healthy"
        assert healthy_rows[0]["value"] == 1

    def test_metric_programming_error_still_fails_closed(self):
        builder = MagicMock()
        builder.metrics = [{"id": "broken", "name": "broken"}]
        builder.metric_info.return_value = {"id": "broken", "name": "broken"}
        builder.build_metric_query.return_value = ("SELECT broken", {})

        with pytest.raises(RuntimeError, match="compiler defect"):
            DashboardViewSet._run_metric_queries(
                builder,
                "traces",
                lambda *_args: (_ for _ in ()).throw(RuntimeError("compiler defect")),
            )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_query_action_missing_project_ids_still_works(
        self, mock_analytics_cls, auth_client, observe_project
    ):
        """Query endpoint accepts requests without project_ids (unified picker)."""
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = [{"time_bucket": "2025-01-01T00:00:00", "value": 123.45}]
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service

        response = auth_client.post(
            "/tracer/dashboard/query/",
            {
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                        "source": "traces",
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == 200

    @pytest.mark.django_db
    def test_query_action_custom_range_has_no_bucket_at_exclusive_end(
        self, auth_client, observe_project
    ):
        """A range ending on a day boundary charts only the days before it."""
        analytics = MagicMock()
        analytics.execute_ch_query.return_value = SimpleNamespace(
            data=[{"time_bucket": datetime(2026, 12, 15, tzinfo=UTC), "value": 12.0}],
            columns=["time_bucket", "value"],
        )

        with (
            patch(
                "tracer.views.dashboard.V2AnalyticsQueryService",
                return_value=analytics,
            ),
            patch(
                "tracer.views.dashboard.read_or_schedule_exact_snapshot",
                return_value=None,
            ),
        ):
            response = auth_client.post(
                "/tracer/dashboard/query/",
                {
                    "project_ids": [str(observe_project.id)],
                    "granularity": "day",
                    "time_range": {
                        "custom_start": "2026-12-15T00:00:00Z",
                        "custom_end": "2026-12-22T00:00:00Z",
                    },
                    "metrics": [
                        {
                            "id": "latency",
                            "name": "latency",
                            "type": "system_metric",
                            "aggregation": "avg",
                            "source": "traces",
                        }
                    ],
                },
                format="json",
            )

        assert response.status_code == 200
        result = response.json()["result"]
        assert result["query_complete"] is True
        [metric] = result["metrics"]
        assert metric["series"]
        for series in metric["series"]:
            points = series["data"]
            assert len(points) == 7
            assert points[0]["timestamp"] == "2026-12-15T00:00:00+00:00"
            assert points[0]["value"] == 12.0
            assert all(
                point["timestamp"] != "2026-12-22T00:00:00+00:00" for point in points
            )

    def test_query_action_simulation_query_defect_fails_closed(
        self,
    ):
        viewset = DashboardViewSet()
        mock_service = MagicMock()
        success_result = MagicMock()
        success_result.data = [
            {"time_bucket": "2025-01-01T00:00:00", "value": 1.0},
        ]
        mock_service.execute_ch_query.side_effect = [
            Exception("Code: 47 unknown column"),
            success_result,
        ]

        sim_config = {
            "workflow": "simulation",
            "workspace_id": str(uuid.uuid4()),
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "duration",
                    "name": "duration",
                    "type": "system_metric",
                    "aggregation": "avg",
                    "source": "simulation",
                },
                {
                    "id": "success_rate",
                    "name": "success_rate",
                    "type": "system_metric",
                    "aggregation": "avg",
                    "source": "simulation",
                },
            ],
        }

        with pytest.raises(Exception, match="Code: 47 unknown column"):
            viewset._run_simulation_analytics_queries(
                mock_service,
                sim_config,
            )

        # Both independent metric reads may already be in flight, but the
        # endpoint must fail the combined response instead of publishing a
        # partial chart that hides the broken query.
        assert mock_service.execute_ch_query.call_count == 2

    @pytest.mark.integration
    @pytest.mark.django_db
    def test_query_action_eval_metric_runs_against_real_ch(
        self,
        observe_project,
        isolated_eval_usage_analytics,
    ):
        """Eval metrics read usage_apicalllog (a non-migrated legacy table).

        The v2 column rewrite must NOT rename `_peerdb_is_deleted` → `is_deleted`
        there; pre-fix this 500'd with "Identifier 'e.is_deleted' cannot be
        resolved". Hits real ClickHouse (no mock) so the SQL is actually parsed.
        """
        query_config = {
            "project_ids": [str(observe_project.id)],
            "granularity": "month",
            "time_range": {"preset": "6M"},
            "metrics": [
                {
                    "id": str(uuid.uuid4()),
                    "name": "conversation_hallucination",
                    "type": "eval_metric",
                    "source": "all",
                    "config_id": str(uuid.uuid4()),  # UUID → no DB lookup
                    "output_type": "SCORE",
                    "aggregation": "count",
                }
            ],
        }
        with (
            patch(
                "tracer.views.dashboard.V2AnalyticsQueryService",
                return_value=isolated_eval_usage_analytics,
            ),
        ):
            # Public dashboard polls intentionally return a non-chartable
            # pending envelope while the exact worker runs out of band. Drive
            # that worker path directly so this integration test still proves
            # the generated eval SQL parses on real CH25.
            response = DashboardWidgetViewSet()._execute_ch_query_config(
                query_config,
                observe_project.workspace,
                _exact_worker=True,
                cache_identity_override={
                    "workspace_id": str(observe_project.workspace_id),
                    "query_config": query_config,
                },
            )
        assert response.status_code == 200
        metrics = response.data["result"]["metrics"]
        assert len(metrics) == 1
        # Query parsed + executed cleanly; no per-widget error attached.
        assert "error" not in metrics[0]

    @pytest.mark.integration
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("filters", "expected_pass_rate"),
        [
            pytest.param([], 4 / 6, id="no_filter_keeps_every_row"),
            pytest.param(
                [_eval_dimension_filter("dataset", "contains", "-prod-")],
                1.0,
                id="dataset_contains_matches_only_this_workspaces_datasets",
            ),
            pytest.param(
                [_eval_dimension_filter("dataset", "not_contains", "-prod-")],
                2 / 4,
                id="dataset_not_contains_keeps_rows_without_a_dataset",
            ),
            pytest.param(
                [_eval_dimension_filter("eval_source", "in", ["dataset_evaluation"])],
                3 / 5,
                id="eval_source_is_excludes_other_sources",
            ),
            pytest.param(
                [
                    {
                        "metric_type": "system_metric",
                        "metric_name": "dataset",
                        "operator": "str_contains",
                        "value": "-prod-",
                    }
                ],
                1.0,
                id="legacy_dataset_filter_without_property_id",
            ),
        ],
    )
    def test_eval_metric_dataset_and_source_filters_chart_only_matching_rows(
        self,
        observe_project,
        isolated_eval_usage_analytics,
        filters,
        expected_pass_rate,
    ):
        ch = isolated_eval_usage_analytics
        workspace = observe_project.workspace
        template_id = str(uuid.uuid4())
        prod, sandbox, other_tenant = (str(uuid.uuid4()) for _ in range(3))
        seeded_at = "now64(6) - toIntervalHour(1)"

        for dataset_id, name, org_id, workspace_id in (
            (prod, "ci-acc-prod-r1", workspace.organization_id, workspace.id),
            (sandbox, "ci-acc-sandbox-r1", workspace.organization_id, workspace.id),
            (other_tenant, "ci-acc-prod-other", uuid.uuid4(), uuid.uuid4()),
        ):
            ch.ch_client.execute(
                f"INSERT INTO {ch.dataset_table} "
                "(id, name, organization_id, workspace_id, created_at, updated_at, "
                "_peerdb_synced_at, _peerdb_version) "
                f"SELECT toUUID('{dataset_id}'), '{name}', toUUID('{org_id}'), "
                f"toUUID('{workspace_id}'), {seeded_at}, {seeded_at}, {seeded_at}, 1"
            )

        # The other tenant's "-prod-" dataset is referenced from this workspace,
        # so only the dataset lookup's tenant scope keeps it out of the match.
        eval_rows = (
            ("dataset_evaluation", prod, "Passed"),
            ("dataset_evaluation", prod, "Passed"),
            ("dataset_evaluation", sandbox, "Passed"),
            ("dataset_evaluation", sandbox, "Failed"),
            ("dataset_evaluation", other_tenant, "Failed"),
            ("tracer", None, "Passed"),
        )
        for row_id, (source, dataset_id, output) in enumerate(eval_rows, start=1):
            config = {"output": {"output": output}}
            if dataset_id:
                config["dataset_id"] = dataset_id
            ch.ch_client.execute(
                f"INSERT INTO {ch.usage_table} "
                "(id, log_id, organization_id, workspace_id, status, config, "
                "source, source_id, created_at, updated_at, _peerdb_synced_at, "
                "_peerdb_is_deleted, _peerdb_version) "
                f"SELECT {row_id}, generateUUIDv4(), "
                f"toUUID('{workspace.organization_id}'), toUUID('{workspace.id}'), "
                f"'success', toJSONString('{json.dumps(config)}'), '{source}', "
                f"'{template_id}', {seeded_at}, {seeded_at}, {seeded_at}, 0, 1"
            )

        query_config = {
            "project_ids": [str(observe_project.id)],
            "granularity": "month",
            "time_range": {"preset": "6M"},
            "metrics": [
                {
                    "id": template_id,
                    "name": "task_completion",
                    "type": "eval_metric",
                    "source": "all",
                    "config_id": template_id,
                    "output_type": "PASS_FAIL",
                    "aggregation": "pass_rate",
                }
            ],
            "filters": filters,
        }
        with patch("tracer.views.dashboard.V2AnalyticsQueryService", return_value=ch):
            response = DashboardWidgetViewSet()._execute_ch_query_config(
                query_config,
                workspace,
                refresh=True,
                _exact_worker=True,
                cache_identity_override={
                    "workspace_id": str(workspace.id),
                    "query_config": query_config,
                },
            )

        assert response.status_code == 200, response.data
        [metric] = response.data["result"]["metrics"]
        assert metric.get("error") is None
        charted = [
            point["value"]
            for series in metric["series"]
            for point in series["data"]
            if point["value"] is not None
        ]
        assert charted == [pytest.approx(expected_pass_rate, abs=1e-6)]

    @pytest.mark.integration
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("filters", "expected_buckets", "expected_unscored"),
        [
            pytest.param([], {0: 1, 2: 1, 5: 1, 9: 1}, 3, id="every_source"),
            pytest.param(
                [_eval_dimension_filter("eval_source", "in", ["tracer"])],
                {0: 1, 2: 1, 9: 1},
                2,
                id="eval_source_filter",
            ),
        ],
    )
    def test_eval_score_distribution_reconciles_with_count_series_on_real_ch(
        self,
        observe_project,
        isolated_eval_usage_analytics,
        filters,
        expected_buckets,
        expected_unscored,
    ):
        ch = isolated_eval_usage_analytics
        workspace = observe_project.workspace
        template_id = str(uuid.uuid4())
        seeded_at = "now64(6) - toIntervalHour(1)"
        # None = no output at all; {"score": "high"} = output with no number.
        outputs = (
            ("tracer", 0.0),
            ("tracer", 0.25),
            ("tracer", 1.0),
            ("tracer", None),
            ("tracer", {"score": "high"}),
            ("dataset_evaluation", 0.5),
            ("dataset_evaluation", None),
        )
        for row_id, (source, output) in enumerate(outputs, start=1):
            config = {"output": {} if output is None else {"output": output}}
            ch.ch_client.execute(
                f"INSERT INTO {ch.usage_table} "
                "(id, log_id, organization_id, workspace_id, status, config, "
                "source, source_id, created_at, updated_at, _peerdb_synced_at, "
                "_peerdb_is_deleted, _peerdb_version) "
                f"SELECT {row_id}, generateUUIDv4(), "
                f"toUUID('{workspace.organization_id}'), toUUID('{workspace.id}'), "
                f"'success', toJSONString('{json.dumps(config)}'), '{source}', "
                f"'{template_id}', {seeded_at}, {seeded_at}, {seeded_at}, 0, 1"
            )

        def run(**mode):
            query_config = {
                "project_ids": [str(observe_project.id)],
                "granularity": "month",
                "time_range": {"preset": "6M"},
                "metrics": [
                    {
                        "id": template_id,
                        "name": "quality",
                        "type": "eval_metric",
                        "source": "traces",
                        "config_id": template_id,
                        "output_type": "SCORE",
                        "aggregation": "count",
                    }
                ],
                "filters": filters,
                **mode,
            }
            with patch(
                "tracer.views.dashboard.V2AnalyticsQueryService", return_value=ch
            ):
                response = DashboardWidgetViewSet()._execute_ch_query_config(
                    query_config,
                    workspace,
                    refresh=True,
                    _exact_worker=True,
                    cache_identity_override={
                        "workspace_id": str(workspace.id),
                        "query_config": query_config,
                    },
                )
            assert response.status_code == 200, response.data
            return response.data["result"]

        [series_metric] = run()["metrics"]
        distribution = run(query_mode="distribution")
        [metric] = distribution["metrics"]
        series_total = sum(
            point["value"] or 0
            for series in series_metric["series"]
            for point in series["data"]
        )
        points = metric["series"][0]["data"]

        counted = {i: p["value"] for i, p in enumerate(points) if p["value"]}

        assert metric.get("error") is None
        assert counted == expected_buckets
        assert (points[0]["bucket_start"], points[-1]["bucket_end"]) == (0.0, 1.0)
        assert metric["unscored_count"] == expected_unscored
        # Scored buckets + "N without score" = the count series, same filters.
        assert sum(counted.values()) + expected_unscored == series_total
        assert metric["query_complete"] is True
        assert metric["query_exact"] is True
        assert distribution["query_provenance"] == "exact_snapshot"

    @pytest.mark.integration
    @pytest.mark.django_db
    def test_eval_scores_on_bucket_edges_land_where_the_reported_edges_say_on_real_ch(
        self, observe_project, isolated_eval_usage_analytics
    ):
        ch = isolated_eval_usage_analytics
        workspace = observe_project.workspace
        template_id = str(uuid.uuid4())
        seeded_at = "now64(6) - toIntervalHour(1)"
        # min 0.2, max 1.0: 0.6 is interior edge 5; 0.28 and 0.52 sit at or
        # next to edges 1 and 4 depending on float rounding.
        scores = (0.2, 0.28, 0.52, 0.6, 0.6, 1.0)
        for row_id, score in enumerate(scores, start=1):
            config = {"output": {"output": score}}
            ch.ch_client.execute(
                f"INSERT INTO {ch.usage_table} "
                "(id, log_id, organization_id, workspace_id, status, config, "
                "source, source_id, created_at, updated_at, _peerdb_synced_at, "
                "_peerdb_is_deleted, _peerdb_version) "
                f"SELECT {row_id}, generateUUIDv4(), "
                f"toUUID('{workspace.organization_id}'), toUUID('{workspace.id}'), "
                f"'success', toJSONString('{json.dumps(config)}'), 'tracer', "
                f"'{template_id}', {seeded_at}, {seeded_at}, {seeded_at}, 0, 1"
            )
        query_config = {
            "project_ids": [str(observe_project.id)],
            "granularity": "month",
            "time_range": {"preset": "6M"},
            "query_mode": "distribution",
            "metrics": [
                {
                    "id": template_id,
                    "name": "quality",
                    "type": "eval_metric",
                    "source": "traces",
                    "config_id": template_id,
                    "output_type": "SCORE",
                    "aggregation": "count",
                }
            ],
            "filters": [],
        }
        with patch("tracer.views.dashboard.V2AnalyticsQueryService", return_value=ch):
            response = DashboardWidgetViewSet()._execute_ch_query_config(
                query_config,
                workspace,
                refresh=True,
                _exact_worker=True,
                cache_identity_override={
                    "workspace_id": str(workspace.id),
                    "query_config": query_config,
                },
            )
        assert response.status_code == 200, response.data
        [metric] = response.data["result"]["metrics"]
        assert metric.get("error") is None
        points = metric["series"][0]["data"]
        last = len(points) - 1

        def reported_bucket(score):
            return next(
                index
                for index, point in enumerate(points)
                if point["bucket_start"] <= score
                and (score < point["bucket_end"] or index == last)
            )

        expected = {}
        for score in scores:
            index = reported_bucket(score)
            expected[index] = expected.get(index, 0) + 1
        counted = {i: p["value"] for i, p in enumerate(points) if p["value"]}
        assert counted == expected
        assert (points[0]["bucket_start"], points[-1]["bucket_end"]) == (0.2, 1.0)
        assert points[5]["bucket_start"] == 0.6
        assert expected[0] == 1 and expected[5] == 2 and expected[9] == 1

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AnalyticsQueryService")
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    def test_filter_values_simulation_excludes_deleted_rows_and_handles_numeric_columns(
        self, _mock_enabled, mock_analytics_cls, auth_client
    ):
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = [{"val": 12.5}]
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service

        response = auth_client.get(
            "/tracer/dashboard/filter_values/?source=simulation&metric_name=duration&metric_type=system_metric"
        )

        assert response.status_code == 200
        sql = mock_service.execute_ch_query.call_args.args[0]
        assert "c.deleted = 0" in sql
        assert "c.duration_seconds IS NOT NULL" in sql
        assert "c.duration_seconds != ''" not in sql
        assert response.json()["result"]["values"] == [{"value": 12.5, "label": "12.5"}]

    @pytest.mark.django_db
    def test_filter_values_simulation_eval_metric_pages_configured_values(
        self,
        auth_client,
        organization,
        workspace,
    ):
        from model_hub.models.evals_metric import EvalTemplate
        from simulate.models import AgentDefinition
        from simulate.models.eval_config import SimulateEvalConfig
        from simulate.models.run_test import RunTest

        agent = AgentDefinition.objects.create(
            agent_name="Filter Value Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+1234567002",
            inbound=True,
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        run_test = RunTest.objects.create(
            name="Filter Value Test",
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
        )
        template = EvalTemplate.objects.create(
            name="Filter Value Eval",
            organization=organization,
            workspace=workspace,
            config={"output": "pass_fail"},
        )
        eval_config = SimulateEvalConfig.objects.create(
            name="Filter Value Eval Config",
            eval_template=template,
            run_test=run_test,
        )
        params = {
            "source": "simulation",
            "metric_name": str(eval_config.id),
            "metric_type": "eval_metric",
            "page_size": 1,
        }

        first = auth_client.get("/tracer/dashboard/filter_values/", params)

        assert first.status_code == 200
        first_result = first.json()["result"]
        assert first_result["values"] == [{"value": "Passed", "label": "Passed"}]
        assert first_result["has_more"] is True
        assert first_result["next_cursor"]

        second = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {**params, "cursor": first_result["next_cursor"]},
        )

        assert second.status_code == 200
        second_result = second.json()["result"]
        assert second_result["values"] == [{"value": "Failed", "label": "Failed"}]
        assert second_result["has_more"] is False
        assert second_result["next_cursor"] is None

    @pytest.mark.django_db
    def test_filter_values_dataset_picker_keeps_active_dataset_scope(
        self, auth_client, organization, workspace
    ):
        Dataset.objects.create(
            name="active", organization=organization, workspace=workspace
        )
        Dataset.objects.create(
            name="deleted", organization=organization, workspace=workspace
        ).delete()

        response = auth_client.get(
            "/tracer/dashboard/filter_values/?source=datasets&metric_name=dataset&metric_type=system_metric"
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {"value": "active", "label": "active"}
        ]

    @pytest.mark.django_db
    @patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields"
    )
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    def test_filter_values_session_uses_remap_survivor_values(
        self,
        _mock_enabled,
        mock_analytics_cls,
        mock_resolve_session_fields,
        auth_client,
        observe_project,
    ):
        survivor_id = str(uuid.uuid4())
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = [{"val": survivor_id}]
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service
        mock_resolve_session_fields.return_value = {
            survivor_id: {
                "external_session_id": None,
                "display_name": None,
            }
        }

        response = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "source": "traces",
                "metric_name": "session",
                "metric_type": "system_metric",
                "project_ids": str(observe_project.id),
            },
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {"value": survivor_id, "label": survivor_id}
        ]
        sql = mock_service.execute_ch_query.call_args.args[0]
        assert "FROM spans" in sql
        assert "trace_session_id_remap" in sql
        assert "filter_value_session_remap.survivor_id" in sql
        assert "latest_spans.raw_value" in sql
        assert "argMax(is_deleted, _version)" in sql

    @pytest.mark.django_db
    @patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields"
    )
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    def test_filter_values_sessions_source_labels_session_ids(
        self,
        _mock_enabled,
        mock_analytics_cls,
        mock_resolve_session_fields,
        auth_client,
        observe_project,
    ):
        session_id = str(uuid.uuid4())
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = [{"val": session_id}]
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service
        mock_resolve_session_fields.return_value = {
            session_id: {
                "external_session_id": "session-alpha",
                "display_name": None,
            }
        }

        response = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "source": "sessions",
                "metric_name": "session",
                "metric_type": "system_metric",
                "project_ids": str(observe_project.id),
            },
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {"value": session_id, "label": "session-alpha"}
        ]

    @pytest.mark.django_db
    @patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields",
        return_value={},
    )
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    def test_filter_values_session_leaves_out_deleted_sessions(
        self,
        _mock_enabled,
        mock_analytics_cls,
        _mock_resolve_session_fields,
        auth_client,
        observe_project,
    ):
        kept, deleted = str(uuid.uuid4()), str(uuid.uuid4())
        mock_service = MagicMock()
        mock_service.execute_ch_query.return_value.data = [
            {"val": deleted},
            {"val": kept},
        ]
        mock_analytics_cls.return_value = mock_service

        with patch(
            "tracer.services.attachments.session_deletion.deleted_survivor_ids",
            return_value={deleted},
        ) as read:
            response = auth_client.get(
                "/tracer/dashboard/filter_values/",
                {
                    "source": "traces",
                    "metric_name": "session",
                    "metric_type": "system_metric",
                    "project_ids": str(observe_project.id),
                },
            )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [{"value": kept, "label": kept}]
        project_ids, session_ids = read.call_args.args
        assert [str(value) for value in project_ids] == [str(observe_project.id)]
        assert set(session_ids) == {deleted, kept}

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    def test_filter_values_sessions_source_uses_span_backed_values(
        self, _mock_enabled, mock_analytics_cls, auth_client, observe_project
    ):
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = [{"val": "gpt-4o-mini"}]
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service

        response = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "source": "sessions",
                "metric_name": "model",
                "metric_type": "system_metric",
                "project_ids": str(observe_project.id),
            },
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {"value": "gpt-4o-mini", "label": "gpt-4o-mini"}
        ]
        sql = mock_service.execute_ch_query.call_args.args[0]
        assert "argMax(tuple(model), _version).1 AS raw_value" in sql
        assert "WHERE latest_is_deleted = 0" in sql

    @pytest.mark.django_db
    @patch(
        "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields"
    )
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    def test_legacy_no_page_session_search_is_raw_and_reports_sample_cap(
        self,
        _mock_enabled,
        mock_analytics_cls,
        mock_resolve_session_fields,
        auth_client,
        observe_project,
    ):
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = [{"val": f"abc123-{index:02d}"} for index in range(21)]
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service
        mock_resolve_session_fields.return_value = {}

        response = auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "source": "traces",
                "metric_name": "session",
                "metric_type": "system_metric",
                "project_ids": str(observe_project.id),
                "search": "abc123",
            },
        )

        sql, params = mock_service.execute_ch_query.call_args.args[:2]
        assert "positionCaseInsensitiveUTF8" in sql
        assert params["filter_value_search"] == "abc123"
        assert params["result_limit"] == 21
        payload = response.json()["result"]
        assert len(payload["values"]) == 20
        assert payload["query_complete"] is False
        assert payload["query_status"] == "sampled"
        assert payload["query_error_code"] == "sample_limit"

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    def test_filter_values_session_no_search_uses_500_row_sentinel(
        self, _mock_enabled, mock_analytics_cls, auth_client, observe_project
    ):
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = []
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service

        auth_client.get(
            "/tracer/dashboard/filter_values/",
            {
                "source": "traces",
                "metric_name": "session",
                "metric_type": "system_metric",
                "project_ids": str(observe_project.id),
            },
        )

        sql, params = mock_service.execute_ch_query.call_args.args[:2]
        assert "positionCaseInsensitiveUTF8" not in sql
        assert "filter_value_search" not in params
        assert params["result_limit"] == 501

    @pytest.mark.django_db
    def test_filter_values_annotation_annotator_returns_project_annotators(
        self, auth_client, project, user, organization, workspace
    ):
        from tracer.services.annotation_label_source import (
            AnnotationLabelScoresCH,
            AnnotationLabelScoresProjectPG,
        )

        with (
            patch.object(
                AnnotationLabelScoresProjectPG,
                "annotator_ids_for_projects",
                return_value=[str(user.id)],
            ),
            patch.object(
                AnnotationLabelScoresCH,
                "annotator_ids_for_projects",
                side_effect=AssertionError("legacy ClickHouse score source used"),
            ),
        ):
            response = auth_client.get(
                "/tracer/dashboard/filter_values/",
                {
                    "source": "traces",
                    "metric_name": "annotator",
                    "metric_type": "annotation_metric",
                    "project_ids": str(project.id),
                },
            )

        assert response.status_code == 200
        values = response.json()["result"]["values"]
        assert values == [
            {
                "value": str(user.id),
                "label": user.name,
                "name": user.name,
                "email": user.email,
                "description": user.email,
            }
        ]

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "name", ["label_name", "my_annotations", "status", "trace_id"]
    )
    def test_filter_values_annotation_pseudo_columns_never_resolve_as_definitions(
        self, auth_client, observe_project, name
    ):
        """Every non-UUID annotation identity the pickers send, not just one.

        These are cross-label selectors served by native readers. Resolving any
        of them as a definition filters AnnotationsLabels on a non-UUID primary
        key, which raises Django's ValidationError -- not a ValueError -- so it
        escapes the definition branch's handlers as an uncaught 500.
        """
        from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
            CurrentDefinitionSource,
        )

        with patch.object(
            CurrentDefinitionSource,
            "resolve",
            autospec=True,
            side_effect=AssertionError(
                f"annotation:{name} must not be resolved as a label definition"
            ),
        ):
            response = auth_client.get(
                "/tracer/dashboard/filter_values/",
                {
                    "source": "traces",
                    "property_id": f"annotation:{name}",
                    "metric_name": name,
                    "metric_type": "annotation_metric",
                    "project_ids": str(observe_project.id),
                },
            )

        assert response.status_code < 500

    @pytest.mark.django_db
    def test_filter_values_annotator_by_registry_id_reaches_the_annotator_reader(
        self, auth_client, observe_project, user, organization, workspace
    ):
        """`annotation:annotator` is the identity the pickers actually send.

        It shares the annotation kind but names a pseudo-column, not a label,
        so resolving it as a definition filters AnnotationsLabels on a non-UUID
        primary key. That raises Django's ValidationError -- not a ValueError --
        which escapes the definition branch's handlers as a 500 before the
        dedicated annotator reader is ever reached.
        """
        from tracer.services.annotation_label_source import (
            AnnotationLabelScoresProjectPG,
        )
        from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
            CurrentDefinitionSource,
        )

        with (
            patch.object(
                AnnotationLabelScoresProjectPG,
                "annotator_ids_for_projects",
                return_value=[str(user.id)],
            ),
            patch.object(
                CurrentDefinitionSource,
                "resolve",
                autospec=True,
                side_effect=AssertionError(
                    "the annotator must not be resolved as a label definition"
                ),
            ),
        ):
            response = auth_client.get(
                "/tracer/dashboard/filter_values/",
                {
                    "source": "traces",
                    "property_id": "annotation:annotator",
                    "metric_name": "annotator",
                    "metric_type": "annotation_metric",
                    "project_ids": str(observe_project.id),
                },
            )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {
                "value": str(user.id),
                "label": user.name,
                "name": user.name,
                "email": user.email,
                "description": user.email,
            }
        ]

    @pytest.mark.django_db
    def test_filter_values_annotation_label_by_registry_id_still_uses_definitions(
        self, auth_client, observe_project, organization, workspace
    ):
        """Routing the annotator away must not take real labels with it."""
        from model_hub.models.choices import AnnotationTypeChoices
        from model_hub.models.develop_annotations import AnnotationsLabels

        label = AnnotationsLabels.objects.create(
            name="Matrix",
            type=AnnotationTypeChoices.CATEGORICAL.value,
            organization=organization,
            workspace=workspace,
            project=observe_project,
            settings={
                "options": [{"label": "accuracy"}, {"label": "coverage"}],
                "strategy": None,
                "auto_annotate": False,
                "multi_choice": True,
                "rule_prompt": "",
            },
        )

        from tracer.services.clickhouse.v2.property_catalog.source_adapters import (
            CurrentDefinitionSource,
        )

        resolve = CurrentDefinitionSource.resolve
        with patch.object(
            CurrentDefinitionSource,
            "resolve",
            autospec=True,
            side_effect=lambda self, **kw: resolve(self, **kw),
        ) as resolved:
            response = auth_client.get(
                "/tracer/dashboard/filter_values/",
                {
                    "source": "traces",
                    "property_id": f"annotation:{label.id}",
                    "metric_name": str(label.id),
                    "metric_type": "annotation_metric",
                    "project_ids": str(observe_project.id),
                },
            )

        # Routing the annotator away must not take real labels with it: a label
        # identity still reaches the definition resolver.
        assert resolved.call_args.kwargs["property_id"] == f"annotation:{label.id}"
        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {"value": "accuracy", "label": "accuracy"},
            {"value": "coverage", "label": "coverage"},
        ]

    @pytest.mark.django_db
    def test_filter_values_annotation_categorical_uses_only_configured_values(
        self, auth_client, project, organization, workspace
    ):
        from model_hub.models.choices import AnnotationTypeChoices
        from model_hub.models.develop_annotations import AnnotationsLabels
        from tracer.services.annotation_label_source import (
            AnnotationLabelScoresProjectPG,
        )

        label = AnnotationsLabels.objects.create(
            name="Matrix",
            type=AnnotationTypeChoices.CATEGORICAL.value,
            organization=organization,
            workspace=workspace,
            project=project,
            settings={
                "options": [{"label": "accuracy"}, {"label": "coverage"}],
                "strategy": None,
                "auto_annotate": False,
                "multi_choice": True,
                "rule_prompt": "",
            },
        )

        with patch.object(
            AnnotationLabelScoresProjectPG,
            "categorical_values_for_label",
            side_effect=AssertionError("configured values must not scan Score history"),
            create=True,
        ):
            response = auth_client.get(
                "/tracer/dashboard/filter_values/",
                {
                    "source": "traces",
                    "metric_name": str(label.id),
                    "metric_type": "annotation_metric",
                    "project_ids": str(project.id),
                },
            )

        assert response.status_code == 200
        values = response.json()["result"]["values"]
        assert values == [
            {"value": "accuracy", "label": "accuracy"},
            {"value": "coverage", "label": "coverage"},
        ]

    @pytest.mark.django_db
    def test_filter_values_annotation_database_error_is_sanitized_503(
        self, auth_client, project, organization, workspace
    ):
        from tracer.services.annotation_label_source import (
            AnnotationLabelScoresProjectPG,
            AnnotationScoreReadUnavailable,
        )

        raw = "private database host and query diagnostics"
        with patch.object(
            AnnotationLabelScoresProjectPG,
            "annotator_ids_for_projects",
            side_effect=AnnotationScoreReadUnavailable(raw),
        ):
            response = auth_client.get(
                "/tracer/dashboard/filter_values/",
                {
                    "source": "traces",
                    "metric_name": "annotator",
                    "metric_type": "annotation_metric",
                    "project_ids": str(project.id),
                },
            )

        assert response.status_code == 503
        assert raw not in str(response.json())


class TestAnnotationLabelScoresCH:
    """Unit tests for the CH readers in AnnotationLabelScoresCH."""

    def _make_ch_client(self, captured: dict):
        mock_client = MagicMock()
        mock_client.execute_read.side_effect = lambda q, p, **kw: (
            captured.update({"query": q, "params": p, "kwargs": kw}) or ([], [], 0)
        )
        return mock_client

    def test_annotator_ids_empty_returns_empty_without_ch(self):
        from tracer.services.annotation_label_source import AnnotationLabelScoresCH

        with patch(
            "tracer.services.clickhouse.client.get_clickhouse_client"
        ) as mock_get:
            result = AnnotationLabelScoresCH().annotator_ids_for_projects([])
        mock_get.assert_not_called()
        assert result == []

    def test_annotator_ids_query_uses_ch_not_dropped_tables(self):
        from tracer.services.annotation_label_source import AnnotationLabelScoresCH

        captured: dict = {}
        mock_client = self._make_ch_client(captured)

        with patch(
            "tracer.services.clickhouse.client.get_clickhouse_client",
            return_value=mock_client,
        ):
            AnnotationLabelScoresCH().annotator_ids_for_projects(["proj-1"])

        sql = captured["query"]
        assert "FROM model_hub_score" in sql
        assert "FROM spans" in sql
        assert "project_id IN %(project_ids)s" in sql
        assert "tracer_observation_span" not in sql
        assert "tracer_trace" not in sql
        assert "tracer_trace_session" not in sql
        assert captured["kwargs"]["timeout_ms"] == (
            settings.CLICKHOUSE_REVIEWED_READ_TIMEOUT_CEILING_MS
        )


class TestDashboardTraceTimeoutSelection:
    def test_default_trace_timeout_uses_reviewed_analytics_budget(self):
        viewset = DashboardViewSet()
        timeout = viewset._get_trace_query_timeout_ms(
            {
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
                "breakdowns": [],
            }
        )
        assert timeout == _DASHBOARD_EXACT_QUERY_TIMEOUT_MS

    def test_project_breakdown_uses_longer_timeout(self):
        viewset = DashboardViewSet()
        timeout = viewset._get_trace_query_timeout_ms(
            {
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
                "breakdowns": [{"type": "system_metric", "name": "project"}],
            }
        )
        assert timeout == _DASHBOARD_EXACT_QUERY_TIMEOUT_MS

    def test_eval_metric_uses_longer_timeout(self):
        viewset = DashboardViewSet()
        timeout = viewset._get_trace_query_timeout_ms(
            {
                "metrics": [
                    {
                        "id": "eval1",
                        "name": "accuracy",
                        "type": "eval_metric",
                        "aggregation": "avg",
                    }
                ],
                "breakdowns": [],
            }
        )
        assert timeout == _DASHBOARD_EXACT_QUERY_TIMEOUT_MS


class TestDashboardMetricSourceNormalization:
    def test_simulation_custom_attribute_is_rerouted_to_traces(self):
        viewset = DashboardViewSet()
        normalized = viewset._normalize_metric_sources(
            [
                {
                    "id": "cost_breakdown.stt",
                    "type": "custom_attribute",
                    "source": "simulation",
                }
            ]
        )

        assert normalized[0]["source"] == "traces"

    def test_non_custom_simulation_metric_keeps_simulation_source(self):
        viewset = DashboardViewSet()
        normalized = viewset._normalize_metric_sources(
            [{"id": "stt_cost", "type": "system_metric", "source": "simulation"}]
        )

        assert normalized[0]["source"] == "simulation"


# ===========================================================================
# Widget Query Execution (mocked ClickHouse)
# ===========================================================================


class TestWidgetQueryExecution:
    @pytest.mark.django_db
    def test_saved_dataset_filter_with_null_source_inherits_workflow(
        self, auth_client, dashboard_widget, workspace, user
    ):
        Dataset.no_workspace_objects.create(
            name="Daily counts",
            organization=workspace.organization,
            workspace=workspace,
            user=user,
        )
        widget = dashboard_widget
        widget.query_config = {
            "workflow": "dataset",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "name": "row_count",
                    "type": "system_metric",
                    "source": "datasets",
                    "aggregation": "count",
                    "filters": [
                        {
                            "metric_name": "cell_status",
                            "metric_type": "system_metric",
                            "operator": "contains",
                            "value": ["error"],
                            "source": None,
                        }
                    ],
                }
            ],
        }
        widget.save(update_fields=["query_config"])
        with (
            patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True),
            patch("tracer.views.dashboard.get_clickhouse_client"),
            patch("tracer.views.dashboard.AnalyticsQueryService"),
            patch(
                "tracer.views.dashboard._read_dashboard_rollup_fast_path",
                return_value=None,
            ),
            patch(
                "tracer.views.dashboard.read_or_schedule_exact_snapshot",
                return_value=None,
            ),
            patch(
                "tracer.views.dashboard._fetch_exact_dashboard_rows",
                return_value=[],
            ) as read,
        ):
            response = auth_client.post(
                f"/tracer/dashboard/{widget.dashboard_id}/widgets/{widget.id}/query/",
                {},
                format="json",
            )

        assert response.status_code == 200
        assert response.json()["result"]["query_complete"] is True
        read.assert_called_once()
        assert "c.status IN %(df_0_val)s" in read.call_args.kwargs["sql"]
        assert read.call_args.kwargs["params"]["df_0_val"] == ["error"]
        query = DashboardWidgetSerializer(widget).data["query_config"]
        assert "source" not in query["metrics"][0]["filters"][0]
        widget.refresh_from_db()
        assert widget.query_config["metrics"][0]["filters"][0]["source"] is None

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=False)
    def test_execute_query_clickhouse_disabled(
        self, mock_enabled, auth_client, dashboard, dashboard_widget
    ):
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/query/"
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.get_clickhouse_client")
    def test_preview_query(
        self, mock_get_client, mock_enabled, auth_client, dashboard, observe_project
    ):
        mock_client = MagicMock()
        # Preview reads go through the measured transport, which reports native
        # rows/bytes progress alongside the rows; this double leaves both
        # unmeasured because the preview assertion is about the response, not
        # about what the statement cost.
        mock_client.execute_read_with_progress.return_value = (
            [(datetime(2025, 1, 1), 50.0)],
            [("time_bucket", "DateTime"), ("value", "Float64")],
            3.0,
            None,
            None,
        )
        mock_get_client.return_value = mock_client

        with patch(
            "tracer.services.clickhouse.v2.query_service.get_v2_query_client",
            return_value=mock_client,
        ):
            response = auth_client.post(
                f"/tracer/dashboard/{dashboard.id}/widgets/preview/",
                {
                    "query_config": {
                        "project_ids": [str(observe_project.id)],
                        "granularity": "day",
                        "time_range": {"preset": "7D"},
                        "metrics": [
                            {
                                "id": "cost",
                                "name": "cost",
                                "type": "system_metric",
                                "aggregation": "sum",
                            }
                        ],
                    }
                },
                format="json",
            )
        assert response.status_code == 200

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    def test_preview_query_missing_config(self, mock_enabled, auth_client, dashboard):
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/preview/",
            {"query_config": {}},
            format="json",
        )
        assert response.status_code == 400


# ===========================================================================
# Model tests
# ===========================================================================


class TestDashboardModel:
    @pytest.mark.django_db
    def test_dashboard_str(self, dashboard):
        assert str(dashboard) == "Test Dashboard"

    @pytest.mark.django_db
    def test_widget_str(self, dashboard_widget):
        assert "Test Dashboard" in str(dashboard_widget)
        assert "Latency Chart" in str(dashboard_widget)

    @pytest.mark.django_db
    def test_dashboard_soft_delete(self, dashboard):
        dashboard.delete()
        dashboard.refresh_from_db()
        assert dashboard.deleted is True
        assert dashboard.deleted_at is not None

    @pytest.mark.django_db
    def test_widget_cascade_visibility(self, dashboard, dashboard_widget):
        """Widgets should be filtered by deleted=False in queryset."""
        dashboard_widget.deleted = True
        dashboard_widget.save()
        active_widgets = DashboardWidget.objects.filter(
            dashboard=dashboard, deleted=False
        )
        assert active_widgets.count() == 0

    @pytest.mark.django_db
    def test_widget_default_values(self, dashboard, user):
        widget = DashboardWidget.objects.create(
            dashboard=dashboard,
            created_by=user,
        )
        assert widget.name == "Untitled"
        assert widget.width == 12
        assert widget.height == 4
        assert widget.position == 0
        assert widget.query_config == {}
        assert widget.chart_config == {}


# ===========================================================================
# Frontend Payload Simulation Tests
# ===========================================================================
# These tests simulate the exact payloads the React frontend sends
# to ensure the full round-trip works without errors.


class TestFrontendPayloadSimulation:
    """Test DashboardQueryBuilder with payloads matching what the frontend sends."""

    # --- System metrics (all aggregations) ---

    @pytest.mark.parametrize("metric_name", list(SYSTEM_METRICS.keys()))
    def test_all_system_metrics(self, metric_name):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": metric_name,
                    "name": metric_name,
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "filters": [],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 1
        sql, params, info = queries[0]
        assert "project_id IN" in sql
        assert "start_time >=" in sql
        assert info["type"] == "system_metric"

    @pytest.mark.parametrize("agg", list(AGGREGATIONS.keys()))
    def test_all_aggregations_with_latency(self, agg):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": agg,
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 1

    # --- Eval metrics (frontend sends config_id as the UUID) ---

    def test_eval_metric_frontend_payload(self):
        eval_uuid = str(uuid.uuid4())
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": eval_uuid,
                    "name": "Coherence",
                    "type": "eval_metric",
                    "config_id": eval_uuid,
                    "aggregation": "avg",
                }
            ],
            "filters": [],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 1
        sql, params, _ = queries[0]
        assert "usage_apicalllog" in sql
        assert params["eval_template_id"] == eval_uuid

    # --- Annotation metrics ---

    def test_annotation_metric_frontend_payload(self):
        label_uuid = str(uuid.uuid4())
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": label_uuid,
                    "name": "Quality",
                    "type": "annotation_metric",
                    "label_id": label_uuid,
                    "aggregation": "avg",
                }
            ],
            "filters": [],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 1
        sql, params, _ = queries[0]
        assert "model_hub_score" in sql
        assert params["annotation_label_id"] == label_uuid

    # --- Custom attribute metrics ---

    def test_custom_attr_number_frontend_payload(self):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": "llm.token_count.prompt",
                    "name": "llm.token_count.prompt",
                    "type": "custom_attribute",
                    "attribute_key": "llm.token_count.prompt",
                    "attribute_type": "number",
                    "aggregation": "avg",
                }
            ],
            "filters": [],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        assert "span_attr_num" in sql
        assert "%(custom_metric_attr_key)s" in sql
        assert "llm.token_count.prompt" not in sql
        assert params["custom_metric_attr_key"] == "llm.token_count.prompt"

    def test_custom_attr_string_frontend_payload(self):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "hour",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "llm.model",
                    "name": "llm.model",
                    "type": "custom_attribute",
                    "attribute_key": "llm.model",
                    "attribute_type": "string",
                    "aggregation": "count",
                }
            ],
            "filters": [],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        # count() aggregation doesn't reference the column, just verify query builds
        assert "FROM spans" in sql
        assert "count()" in sql

    # --- Multiple metrics at once ---

    def test_mixed_metrics_frontend_payload(self):
        eval_uuid = str(uuid.uuid4())
        config = {
            "project_ids": ["proj-1", "proj-2"],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                },
                {
                    "id": "cost",
                    "name": "cost",
                    "type": "system_metric",
                    "aggregation": "sum",
                },
                {
                    "id": eval_uuid,
                    "name": "Coherence",
                    "type": "eval_metric",
                    "config_id": eval_uuid,
                    "aggregation": "avg",
                },
            ],
            "filters": [],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 3

    # --- Filters ---

    def test_system_filter_frontend_payload(self):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "cost",
                    "operator": "greater_than",
                    "value": "0.01",
                }
            ],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        assert "cost" in sql
        assert params["f_0_val"] == 0.01

    def test_custom_attr_filter_frontend_payload(self):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "filters": [
                {
                    "metric_type": "custom_attribute",
                    "metric_name": "llm.model",
                    "operator": "contains",
                    "value": "gpt-4",
                    "attribute_type": "string",
                }
            ],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        assert "span_attr_str" in sql
        # The attribute key is bound as data, never interpolated into the SQL
        # text, so the key reaches ClickHouse through the parameter the map
        # access references rather than appearing in the statement itself.
        assert "span_attr_str[%(_legacy_attr_key_0)s]" in sql
        assert params["_legacy_attr_key_0"] == "llm.model"

    def test_eval_filter_frontend_payload(self):
        eval_uuid = str(uuid.uuid4())
        workspace_uuid = str(uuid.uuid4())
        config = {
            "project_ids": ["proj-1"],
            "organization_id": str(uuid.uuid4()),
            "workspace_id": workspace_uuid,
            "granularity": "day",
            "time_range": {
                "custom_start": "2026-01-01T00:00:00Z",
                "custom_end": "2026-07-01T00:00:00Z",
            },
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "filters": [
                {
                    "metric_type": "eval_metric",
                    "metric_name": eval_uuid,
                    "operator": "greater_than",
                    "value": "0.5",
                    "output_type": "SCORE",
                }
            ],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, params, _ = queries[0]
        compact_sql = " ".join(sql.split())

        assert "eval_score" in sql
        assert "(project_id, trace_id) IN" in sql
        assert "usage_apicalllog FINAL" not in sql
        assert "FROM usage_apicalllog AS usage_s_eval_filter_scan_0" in compact_sql
        assert (
            "PREWHERE usage_s_eval_filter_scan_0.workspace_id = "
            "toUUID(%(s_scope_id_0)s)"
        ) in compact_sql
        assert "usage_s_eval_filter_scan_0.created_at >= %(start_date)s" in compact_sql
        assert "usage_s_eval_filter_scan_0.created_at < %(end_date)s" in compact_sql
        assert (
            "ORDER BY usage_s_eval_filter_scan_0._peerdb_version DESC "
            "LIMIT 1 BY usage_s_eval_filter_scan_0.id"
        ) in compact_sql
        assert "usage_s_eval_filter_latest_0._peerdb_is_deleted = 0" in compact_sql
        assert "usage_s_eval_filter_latest_0.deleted = 0" in compact_sql
        assert "usage_s_eval_filter_latest_0.status = 'success'" in compact_sql
        assert params["s_scope_id_0"] == workspace_uuid
        assert params["start_date"] == datetime(2026, 1, 1, tzinfo=UTC)
        assert params["end_date"] == datetime(2026, 7, 1, tzinfo=UTC)

    def test_annotation_filter_bounds_final_before_json_value_filter(self):
        organization_uuid = str(uuid.uuid4())
        label_uuid = str(uuid.uuid4())
        config = {
            "project_ids": ["proj-1"],
            "organization_id": organization_uuid,
            "workspace_id": str(uuid.uuid4()),
            "granularity": "day",
            "time_range": {
                "custom_start": "2026-01-01T00:00:00Z",
                "custom_end": "2026-07-01T00:00:00Z",
            },
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "filters": [
                {
                    "metric_type": "annotation_metric",
                    "metric_name": label_uuid,
                    "operator": "greater_than",
                    "value": "0.5",
                }
            ],
            "breakdowns": [],
        }

        sql, params, _ = DashboardQueryBuilder(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert (
            "FROM model_hub_score AS annotation_s_filter_0 FINAL PREWHERE"
            in compact_sql
        )
        assert (
            "annotation_s_filter_0.label_id = toUUID(%(s_label_id_0)s)" in compact_sql
        )
        assert (
            "annotation_s_filter_0.organization_id = toUUID(%(s_ann_org_id_0)s)"
        ) in compact_sql
        assert "annotation_s_filter_0.created_at >= %(start_date)s" in compact_sql
        assert "annotation_s_filter_0.created_at < %(end_date)s" in compact_sql
        assert "annotation_s_filter_0._peerdb_is_deleted = 0" in compact_sql
        assert "annotation_s_filter_0.deleted = 0" in compact_sql
        assert "direct_annotation.trace_id IS NOT NULL" in compact_sql
        assert "observation_span_id AS observation_span_id" in compact_sql
        assert (
            "SELECT DISTINCT annotation_membership.project_id, "
            "annotation_membership.trace_id"
        ) in compact_sql
        assert params["s_ann_org_id_0"] == organization_uuid
        assert params["s_label_id_0"] == label_uuid
        assert params["start_date"] == datetime(2026, 1, 1, tzinfo=UTC)
        assert params["end_date"] == datetime(2026, 7, 1, tzinfo=UTC)

    # --- Breakdowns ---

    def test_breakdown_model_frontend_payload(self):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "breakdowns": [{"name": "model", "type": "system_metric"}],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "breakdown_value" in sql
        assert "model" in sql

    def test_breakdown_custom_attr_frontend_payload(self):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "breakdowns": [
                {
                    "name": "llm.model",
                    "type": "custom_attribute",
                    "attribute_type": "string",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        sql, _, _ = queries[0]
        assert "span_attr_str" in sql
        assert "breakdown_value" in sql

    # --- Time ranges ---

    @pytest.mark.parametrize(
        "preset", ["30m", "6h", "today", "yesterday", "7D", "30D", "3M", "6M", "12M"]
    )
    def test_all_time_presets(self, preset):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": preset},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 1

    # --- Edge cases ---

    def test_empty_filters_and_breakdowns(self):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
            "filters": [],
            "breakdowns": [],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 1

    def test_five_metrics_max(self):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [
                {
                    "id": name,
                    "name": name,
                    "type": "system_metric",
                    "aggregation": "avg",
                }
                for name in ["latency", "cost", "tokens", "error_rate", "input_tokens"]
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 5

    def test_format_results_full_roundtrip(self):
        config = {
            "project_ids": ["proj-1"],
            "granularity": "day",
            "time_range": {
                "custom_start": "2025-01-01T00:00:00",
                "custom_end": "2025-01-03T23:59:59",
            },
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                },
                {
                    "id": "cost",
                    "name": "cost",
                    "type": "system_metric",
                    "aggregation": "sum",
                },
            ],
        }
        builder = DashboardQueryBuilder(config)
        queries = builder.build_all_queries()
        assert len(queries) == 2

        # Simulate ClickHouse returning data
        mock_results = [
            (
                queries[0][2],  # metric_info
                [
                    {"time_bucket": datetime(2025, 1, 1), "value": 100.5},
                    {"time_bucket": datetime(2025, 1, 2), "value": 120.3},
                ],
            ),
            (
                queries[1][2],
                [
                    {"time_bucket": datetime(2025, 1, 1), "value": 0.05},
                    {"time_bucket": datetime(2025, 1, 2), "value": 0.08},
                ],
            ),
        ]
        result = builder.format_results(mock_results)

        assert "metrics" in result
        assert len(result["metrics"]) == 2
        assert result["granularity"] == "day"
        assert result["metrics"][0]["name"] == "latency"
        assert result["metrics"][0]["unit"] == "ms"
        assert result["metrics"][1]["name"] == "cost"
        assert result["metrics"][1]["unit"] == "$"
        # 3 day buckets (Jan 1-3), 2 with data + 1 filled with null
        data = result["metrics"][0]["series"][0]["data"]
        assert len(data) == 3
        non_null = [d for d in data if d["value"] is not None]
        assert len(non_null) == 2


# ===========================================================================
# Security and Edge Case Tests
# ===========================================================================


class TestQueryBuilderSecurity:
    """Security tests for DashboardQueryBuilder to prevent injection and misuse."""

    def test_unknown_metric_name_falls_back_to_custom_attribute(
        self, sample_query_config
    ):
        """Verify that passing an unknown metric_name falls back to custom attribute query."""
        sample_query_config["metrics"] = [
            {
                "name": "nonexistent_metric",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ]
        builder = DashboardQueryBuilder(sample_query_config)
        sql, params = builder.build_metric_query(sample_query_config["metrics"][0])
        # Falls back to custom attribute — queries span_attr_num map
        assert "span_attr_num" in sql or "span_attr_str" in sql

    def test_sql_looking_fallback_metric_name_is_bound(self, sample_query_config):
        """The legacy custom-attribute fallback binds names as data, never SQL."""
        sample_query_config["metrics"] = [
            {
                "name": "1; DROP TABLE spans--",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ]
        builder = DashboardQueryBuilder(sample_query_config)
        sql, params = builder.build_metric_query(sample_query_config["metrics"][0])
        # Preserve the existing system-name normalization before fallback.
        key = sample_query_config["metrics"][0]["name"].lower()
        assert params["custom_metric_attr_key"] == key
        assert params["project_ids"] == sample_query_config["project_ids"]
        assert key not in sql
        assert "span_attr_num[%(custom_metric_attr_key)s]" in sql
        literal = finalize_query("%(key)s", {"key": key})
        assert f"span_attr_num[{literal}]" in finalize_query(sql, params)

    def test_like_metacharacters_escaped(self):
        """Verify that _coerce_filter_value escapes % in LIKE patterns."""
        result = _coerce_filter_value("100%", "str_contains")
        assert result == "%100\\%%"

    def test_like_underscore_escaped(self):
        """Verify that _coerce_filter_value escapes underscore in LIKE patterns."""
        result = _coerce_filter_value("test_val", "str_contains")
        assert "\\_" in result
        assert result == "%test\\_val%"

    def test_filter_value_parameterized_not_interpolated(self, sample_query_config):
        """Verify filter values go through %(param)s placeholders, not f-string interpolation."""
        sample_query_config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "latency",
                "operator": "greater_than",
                "value": 100,
            }
        ]
        builder = DashboardQueryBuilder(sample_query_config)
        sql, params = builder.build_metric_query(sample_query_config["metrics"][0])
        # The SQL should use %(f_0_val)s placeholder, not the raw value
        assert "%(f_0_val)s" in sql
        assert "f_0_val" in params

    def test_aggregation_fallback_uses_avg(self, sample_query_config):
        """Verify unknown aggregation falls back to avg safely."""
        sample_query_config["metrics"] = [
            {
                "name": "latency",
                "type": "system_metric",
                "aggregation": "unknown_agg_xyz",
            }
        ]
        builder = DashboardQueryBuilder(sample_query_config)
        sql, _ = builder.build_metric_query(sample_query_config["metrics"][0])
        # AGGREGATIONS.get("unknown_agg_xyz", "avg({col})") falls back to avg
        assert "avg(" in sql


class TestQueryBuilderEdgeCases:
    """Edge case tests for DashboardQueryBuilder."""

    def test_empty_metrics_list(self, sample_query_config):
        """Verify build_all_queries handles empty metrics gracefully."""
        sample_query_config["metrics"] = []
        builder = DashboardQueryBuilder(sample_query_config)
        results = builder.build_all_queries()
        assert results == []

    def test_single_metric_no_breakdown(self, sample_query_config):
        """Basic case with one metric, no filters, no breakdowns."""
        sample_query_config["filters"] = []
        sample_query_config["breakdowns"] = []
        builder = DashboardQueryBuilder(sample_query_config)
        results = builder.build_all_queries()
        assert len(results) == 1
        sql, params, info = results[0]
        assert "time_bucket" in sql
        assert "breakdown_value" not in sql
        assert info["name"] == "latency"

    def test_breakdown_series_are_capped_and_the_total_is_declared(
        self, sample_query_config
    ):
        """A wide breakdown is cut at the ceiling and says how wide it was."""
        sample_query_config["time_range"] = {
            "custom_start": "2025-01-01T00:00:00",
            "custom_end": "2025-01-02T00:00:00",
        }
        sample_query_config["breakdowns"] = [{"name": "model", "type": "system_metric"}]
        builder = DashboardQueryBuilder(sample_query_config)
        # Generate 150 breakdown values
        rows = [
            {
                "time_bucket": datetime(2025, 1, 1),
                "value": float(i),
                "breakdown_value": f"model-{i}",
            }
            for i in range(150)
        ]
        result = builder.format_results(
            [({"id": "latency", "name": "latency", "aggregation": "avg"}, rows)]
        )
        metric = result["metrics"][0]
        series = metric["series"]
        ceiling = settings.DASHBOARD_BREAKDOWN_MAX_SERIES
        assert len(series) == ceiling
        assert [item["name"] for item in series] == [
            f"model-{i}" for i in range(149, 149 - ceiling, -1)
        ]
        assert metric["series_total"] == 150
        assert metric["series_truncated"] is True
        assert series[-1]["data"][0]["value"] == float(150 - ceiling)

    def test_zero_total_in_pie_data(self, sample_query_config):
        """Verify no division by zero when all values are zero."""
        sample_query_config["time_range"] = {
            "custom_start": "2025-01-01T00:00:00",
            "custom_end": "2025-01-02T00:00:00",
        }
        builder = DashboardQueryBuilder(sample_query_config)
        rows = [
            {"time_bucket": datetime(2025, 1, 1), "value": 0},
        ]
        result = builder.format_results(
            [({"id": "latency", "name": "latency", "aggregation": "avg"}, rows)]
        )
        # Should complete without error
        assert result["metrics"][0]["series"][0]["data"][0]["value"] == 0

    def test_custom_date_range_parsing(self, sample_query_config):
        """Verify custom start/end dates are parsed correctly."""
        sample_query_config["time_range"] = {
            "custom_start": "2024-06-15T10:30:00",
            "custom_end": "2024-06-20T18:00:00",
        }
        builder = DashboardQueryBuilder(sample_query_config)
        start, end = builder.parse_time_range()
        assert start.year == 2024
        assert start.month == 6
        assert start.day == 15
        assert start.hour == 10
        assert end.day == 20
        assert end.hour == 18

    def test_minute_granularity_generates_correct_buckets(self):
        """Verify bucket count for 1-hour range with minute granularity."""
        start = datetime(2025, 1, 1, 0, 0, 0)
        end = datetime(2025, 1, 1, 1, 0, 0)
        buckets = _generate_time_buckets(start, end, "minute")
        # 0:00 through 0:59, end exclusive = 60 buckets
        assert len(buckets) == 60
        assert buckets[-1] == "2025-01-01T00:59:00"

    def test_very_large_time_range_buckets(self):
        """Verify 12M with minute granularity produces output (potentially large but bounded)."""
        start = datetime(2024, 1, 1, 0, 0, 0)
        end = datetime(2024, 1, 2, 0, 0, 0)  # 1 day at minute granularity
        buckets = _generate_time_buckets(start, end, "minute")
        # 1440 minutes in a day, end exclusive
        assert len(buckets) == 1440

    def test_day_buckets_exclude_boundary_end(self):
        start = datetime(2026, 12, 15, tzinfo=UTC)
        end = datetime(2026, 12, 22, tzinfo=UTC)
        buckets = _generate_time_buckets(start, end, "day")
        assert len(buckets) == 7
        assert buckets[0] == "2026-12-15T00:00:00+00:00"
        assert buckets[-1] == "2026-12-21T00:00:00+00:00"
        assert end.isoformat() not in buckets

    def test_hour_buckets_keep_partial_last_bucket(self):
        start = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)
        end = datetime(2026, 12, 15, 10, 30, tzinfo=UTC)
        buckets = _generate_time_buckets(start, end, "hour")
        assert buckets[-1] == "2026-12-15T10:00:00+00:00"

    def test_week_buckets_exclude_boundary_end(self):
        start = datetime(2026, 12, 14, tzinfo=UTC)
        end = datetime(2026, 12, 28, tzinfo=UTC)
        buckets = _generate_time_buckets(start, end, "week")
        assert len(buckets) == 2
        assert end.isoformat() not in buckets

    def test_month_buckets_exclude_boundary_end(self):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        end = datetime(2026, 4, 1, tzinfo=UTC)
        assert len(_generate_time_buckets(start, end, "month")) == 3

    def test_year_buckets_exclude_boundary_end(self):
        start = datetime(2025, 1, 1, tzinfo=UTC)
        end = datetime(2027, 1, 1, tzinfo=UTC)
        assert len(_generate_time_buckets(start, end, "year")) == 2

    def test_empty_boundary_window_has_no_buckets(self):
        moment = datetime(2026, 12, 15, tzinfo=UTC)
        assert _generate_time_buckets(moment, moment, "day") == []

    def test_empty_unaligned_window_has_floored_bucket(self):
        moment = datetime(2026, 12, 15, 10, 30, tzinfo=UTC)
        assert _generate_time_buckets(moment, moment, "hour") == [
            "2026-12-15T10:00:00+00:00"
        ]

    def test_preset_ranges_all_valid(self):
        """Verify all PRESET_RANGES produce valid (start, end) tuples."""
        for preset_key in PRESET_RANGES:
            config = {
                "project_ids": ["test-project"],
                "granularity": "day",
                "time_range": {"preset": preset_key},
                "metrics": [],
            }
            builder = DashboardQueryBuilder(config)
            start, end = builder.parse_time_range()
            assert isinstance(start, datetime)
            assert isinstance(end, datetime)
            assert start <= end, f"Preset {preset_key}: start > end"

    def test_granularity_to_ch_mapping(self):
        """Verify all granularities map to valid ClickHouse functions."""
        expected_functions = {
            "minute": "toStartOfMinute",
            "hour": "toStartOfHour",
            "day": "toStartOfDay",
            "week": "toMonday",
            "month": "toStartOfMonth",
            "year": "toStartOfYear",
        }
        for gran, expected_fn in expected_functions.items():
            assert GRANULARITY_TO_CH[gran] == expected_fn


class TestDashboardQuerySerializer:
    """Tests for the DashboardQuerySerializer validation."""

    def test_valid_query_config_passes(self):
        """Verify a fully valid query config passes serializer validation."""
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {"name": "latency", "type": "system_metric", "aggregation": "avg"}
            ],
        }
        serializer = DashboardQuerySerializer(data=data)
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["allow_sampled"] is False

        opted_in = DashboardQuerySerializer(data={**data, "allow_sampled": True})
        assert opted_in.is_valid(), opted_in.errors
        assert opted_in.validated_data["allow_sampled"] is True

    @pytest.mark.django_db
    def test_reversed_custom_range_is_rejected(self, auth_client, sample_query_config):
        sample_query_config["time_range"] = {
            "custom_start": "2025-01-02T00:00:00Z",
            "custom_end": "2025-01-01T00:00:00Z",
        }
        with patch.object(
            DashboardWidgetViewSet, "_execute_ch_query_config"
        ) as execute:
            response = auth_client.post(
                "/tracer/dashboard/query/", sample_query_config, format="json"
            )
        assert response.status_code == 400
        assert "custom_start must not be after custom_end" in response.content.decode()
        execute.assert_not_called()

    @pytest.mark.parametrize(
        "aggregations, expected",
        [(["avg", "avg"], ["avg"]), (["max", "avg", "max"], ["max", "avg"])],
    )
    def test_exact_duplicate_metric_runs_once(self, aggregations, expected):
        metric = {
            "id": "response_time",
            "name": "response_time",
            "type": "system_metric",
            "source": "datasets",
        }
        serializer = DashboardReadQuerySerializer(
            data={
                "workflow": "dataset",
                "time_range": {"preset": "7D"},
                "metrics": [{**metric, "aggregation": agg} for agg in aggregations],
            }
        )
        assert serializer.is_valid(), serializer.errors
        builder = DatasetQueryBuilder(serializer.validated_data)
        fetch = MagicMock(return_value=[])
        rows = DashboardViewSet._run_metric_queries(builder, "datasets", fetch)
        metrics = builder.format_results(rows)["metrics"]

        assert fetch.call_count == len(expected)
        assert [item["aggregation"] for item in metrics] == expected
        assert all(len(item["series"]) == 1 for item in metrics)

    @pytest.mark.parametrize("per_metric", [False, True], ids=["global", "metric"])
    def test_trace_status_filter_respects_source(self, sample_query_config, per_metric):
        sample_query_config["time_range"] = {
            "custom_start": "2025-01-01T00:00:00Z",
            "custom_end": "2025-01-02T00:00:00Z",
        }
        owner = sample_query_config["metrics"][0] if per_metric else sample_query_config

        def query():
            serializer = DashboardReadQuerySerializer(data=sample_query_config)
            assert serializer.is_valid(), serializer.errors
            config = _normalize_dashboard_query_filters(serializer.validated_data)
            sql, params, _ = _build_v2_metric_for_snapshot_mode(
                config, latest_state=True
            )
            return sql, params

        baseline = query()
        item = {
            "column_id": "status",
            "source": "prompts",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "ERROR",
            },
        }
        owner["filters"] = [item]
        assert query() == baseline
        owner["filters"] = [{**item, "source": "traces"}]
        sql, params = query()
        assert "status = %(f_0_val)s" in sql
        assert params["f_0_val"] == "ERROR"

    def test_metric_identity_includes_filters(self, sample_query_config):
        metric = sample_query_config["metrics"][0]
        sample_query_config["metrics"] = [
            {
                **metric,
                "filters": [
                    {
                        "column_id": "status",
                        "filter_config": {
                            "filter_type": "text",
                            "filter_op": "equals",
                            "filter_value": value,
                            "col_type": "SYSTEM_METRIC",
                        },
                    }
                ],
            }
            for value in ("OK", "ERROR", "OK")
        ]
        serializer = DashboardReadQuerySerializer(data=sample_query_config)
        assert serializer.is_valid(), serializer.errors
        assert [
            item["filters"][0]["filter_config"]["filter_value"]
            for item in serializer.validated_data["metrics"]
        ] == ["OK", "ERROR"]

    def test_numeric_custom_metric_infers_number_when_frontend_omits_type(self):
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "6M"},
            "granularity": "month",
            "metrics": [
                {
                    "name": "call.total_turns",
                    "type": "custom_attribute",
                    "aggregation": "avg",
                    "attribute_key": "call.total_turns",
                }
            ],
        }

        serializer = DashboardQuerySerializer(data=data)

        assert serializer.is_valid(), serializer.errors
        metric = serializer.validated_data["metrics"][0]
        assert metric["attribute_type"] == "number"
        sql, params = DashboardQueryBuilderV2(
            serializer.validated_data
        ).build_metric_query(metric)
        assert "avg(attrs_number[%(custom_metric_attr_key)s])" in sql
        assert "latest_custom_metric_spans AS" not in sql
        assert "FINAL" not in without_query_settings(sql)
        assert "mapContains(" in sql
        assert "is_deleted = 0" in sql
        assert params["custom_metric_attr_key"] == "call.total_turns"

    @pytest.mark.parametrize("aggregation", ["min", "max"])
    def test_min_max_custom_metric_infer_numeric_map_when_type_is_omitted(
        self, aggregation
    ):
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "6M"},
            "granularity": "month",
            "metrics": [
                {
                    "name": "call.total_turns",
                    "type": "custom_attribute",
                    "aggregation": aggregation,
                    "attribute_key": "call.total_turns",
                }
            ],
        }

        serializer = DashboardQuerySerializer(data=data)

        assert serializer.is_valid(), serializer.errors
        metric = serializer.validated_data["metrics"][0]
        assert metric["attribute_type"] == "number"
        sql, params = DashboardQueryBuilderV2(
            serializer.validated_data
        ).build_metric_query(metric)
        assert f"{aggregation}(attrs_number[%(custom_metric_attr_key)s])" in sql
        assert "latest_custom_metric_spans AS" not in sql
        assert "FINAL" not in without_query_settings(sql)
        assert "mapContains(attrs_number, %(custom_metric_attr_key)s)" in sql
        assert params["custom_metric_attr_key"] == "call.total_turns"

    def test_text_custom_metric_count_keeps_string_default_when_type_is_omitted(self):
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {
                    "name": "final_status",
                    "type": "custom_attribute",
                    "aggregation": "count_distinct",
                    "attribute_key": "final_status",
                }
            ],
        }

        serializer = DashboardQuerySerializer(data=data)

        assert serializer.is_valid(), serializer.errors
        metric = serializer.validated_data["metrics"][0]
        assert metric["attribute_type"] == "string"
        sql, _params = DashboardQueryBuilderV2(
            serializer.validated_data
        ).build_metric_query(metric)
        assert "uniqExact(attrs_string[%(custom_metric_attr_key)s])" in sql

    def test_canonical_filters_with_source_metadata_pass(self):
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                    "filters": [
                        {
                            "column_id": "status",
                            "source": "traces",
                            "filter_config": {
                                "filter_type": "text",
                                "filter_op": "in",
                                "filter_value": ["OK"],
                                "col_type": "SYSTEM_METRIC",
                            },
                        }
                    ],
                }
            ],
            "filters": [
                {
                    "column_id": "latency",
                    "source": "traces",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 100,
                        "col_type": "SYSTEM_METRIC",
                    },
                }
            ],
        }
        serializer = DashboardQuerySerializer(data=data)

        assert serializer.is_valid(), serializer.errors
        normalized = _normalize_dashboard_query_filters(serializer.validated_data)
        assert normalized["filters"][0] == {
            "metric_type": "system_metric",
            "metric_name": "latency",
            "operator": "greater_than",
            "value": 100,
            "source": "traces",
            "canonical_filter": {
                "column_id": "latency",
                "source": "traces",
                "filter_config": {
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": 100,
                    "col_type": "SYSTEM_METRIC",
                },
            },
        }
        assert normalized["metrics"][0]["filters"][0]["operator"] == "contains"

    def test_legacy_dashboard_filter_shape_fails_global_serializer(self):
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {"name": "latency", "type": "system_metric", "aggregation": "avg"}
            ],
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "latency",
                    "operator": "greater_than",
                    "value": 100,
                }
            ],
        }
        serializer = DashboardQuerySerializer(data=data)

        assert not serializer.is_valid()
        assert "filters" in serializer.errors

    def test_legacy_dashboard_filter_shape_fails_metric_serializer(self):
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                    "source": "traces",
                    "filters": [
                        {
                            "metric_type": "system_metric",
                            "metric_name": "latency",
                            "operator": "greater_than",
                            "value": 100,
                        }
                    ],
                }
            ],
        }
        serializer = DashboardQuerySerializer(data=data)

        assert not serializer.is_valid()
        assert "metrics" in serializer.errors

    def test_read_query_serializer_restores_legacy_metric_filters(self):
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                    "source": "traces",
                    "filters": [
                        {
                            "metric_name": "status",
                            "metric_type": "system_metric",
                            "operator": "equal_to",
                            "source": "traces",
                            "value": "OK",
                        }
                    ],
                }
            ],
        }

        serializer = DashboardReadQuerySerializer(data=data)

        assert serializer.is_valid(), serializer.errors
        restored = serializer.validated_data["metrics"][0]["filters"][0]
        assert restored["column_id"] == "status"
        assert restored["filter_config"] == {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "OK",
            "col_type": "SYSTEM_METRIC",
        }

    def test_metric_rejects_camel_case_display_name(self):
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {
                    "name": "latency",
                    "displayName": "Latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                    "source": "traces",
                }
            ],
        }
        serializer = DashboardQuerySerializer(data=data)

        assert not serializer.is_valid()
        assert "metrics" in serializer.errors

    def test_breakdown_rejects_camel_case_output_type(self):
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {
                    "name": "latency",
                    "type": "system_metric",
                    "aggregation": "avg",
                    "source": "traces",
                }
            ],
            "breakdowns": [
                {
                    "name": "quality",
                    "type": "eval_metric",
                    "source": "traces",
                    "outputType": "CHOICE",
                }
            ],
        }
        serializer = DashboardQuerySerializer(data=data)

        assert not serializer.is_valid()
        assert "breakdowns" in serializer.errors

    def test_missing_metrics_fails(self):
        """Verify missing metrics field fails validation."""
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
        }
        serializer = DashboardQuerySerializer(data=data)
        assert not serializer.is_valid()
        assert "metrics" in serializer.errors

    def test_empty_metrics_list_fails(self):
        """Verify empty metrics list fails validation (min_length=1)."""
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [],
        }
        serializer = DashboardQuerySerializer(data=data)
        assert not serializer.is_valid()
        assert "metrics" in serializer.errors

    def test_too_many_metrics_fails(self):
        """Verify >5 metrics fails validation (max_length=5)."""
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "day",
            "metrics": [
                {"name": f"m{i}", "type": "system_metric", "aggregation": "avg"}
                for i in range(6)
            ],
        }
        serializer = DashboardQuerySerializer(data=data)
        assert not serializer.is_valid()
        assert "metrics" in serializer.errors

    def test_invalid_granularity_fails(self):
        """Verify an invalid granularity value fails validation."""
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "time_range": {"preset": "7D"},
            "granularity": "microsecond",
            "metrics": [
                {"name": "latency", "type": "system_metric", "aggregation": "avg"}
            ],
        }
        serializer = DashboardQuerySerializer(data=data)
        assert not serializer.is_valid()
        assert "granularity" in serializer.errors

    def test_missing_time_range_uses_default(self):
        """Verify missing time_range fails validation (required=True)."""
        data = {
            "workflow": "observability",
            "project_ids": ["proj-1"],
            "granularity": "day",
            "metrics": [
                {"name": "latency", "type": "system_metric", "aggregation": "avg"}
            ],
        }
        serializer = DashboardQuerySerializer(data=data)
        assert not serializer.is_valid()
        assert "time_range" in serializer.errors


class TestFilterOperators:
    """Tests for FILTER_OPERATORS templates producing valid SQL patterns."""

    def test_all_filter_operators_produce_valid_sql(self):
        """Iterate FILTER_OPERATORS dict, verify each template produces valid SQL."""
        for op_name, template in FILTER_OPERATORS.items():
            # Templates with format placeholders need prefix and idx
            if "{prefix}" in template and "{idx}" in template:
                result = template.format(prefix="f_", idx=0)
            else:
                result = template
            # Should produce a non-empty string
            assert len(result) > 0, f"Operator {op_name} produced empty SQL"
            # Should not contain un-replaced format placeholders
            assert "{" not in result, (
                f"Operator {op_name} has unresolved placeholder: {result}"
            )

    def test_between_operator_requires_two_values(self, sample_query_config):
        """Verify between operator with non-list value is skipped."""
        sample_query_config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "latency",
                "operator": "between",
                "value": "single_value",  # Should be a list of 2
            }
        ]
        builder = DashboardQueryBuilder(sample_query_config)
        sql, params = builder.build_metric_query(sample_query_config["metrics"][0])
        # Should not have BETWEEN since value is not a list of 2
        assert "BETWEEN" not in sql

    def test_string_contains_case_insensitive(self):
        """Verify str_contains uses LIKE (case-insensitive matching via _coerce_filter_value)."""
        assert "LIKE" in FILTER_OPERATORS["str_contains"]

    def test_is_set_operator_generates_not_null(self):
        """Verify is_set produces != '' (NOT NULL equivalent for strings)."""
        assert FILTER_OPERATORS["is_set"] == "!= ''"

    def test_is_not_set_operator_generates_null(self):
        """Verify is_not_set produces = '' (NULL equivalent for strings)."""
        assert FILTER_OPERATORS["is_not_set"] == "= ''"


class TestDashboardQueryBuilderBase:
    """Tests for the DashboardQueryBuilderBase shared base class."""

    def test_base_class_build_metric_query_raises_not_implemented(self):
        """Verify that calling build_metric_query on the base class raises NotImplementedError."""
        config = {
            "granularity": "day",
            "metrics": [
                {"name": "test", "type": "system_metric", "aggregation": "avg"}
            ],
        }
        base = DashboardQueryBuilderBase(config)
        with pytest.raises(NotImplementedError):
            base.build_metric_query(config["metrics"][0])

    def test_base_class_build_all_queries_dispatches_to_subclass(self):
        """Verify build_all_queries calls build_metric_query for each metric."""

        class TestSubclass(DashboardQueryBuilderBase):
            def build_metric_query(self, metric):
                return f"SELECT 1 -- {metric['name']}", {"key": "val"}

            def parse_time_range(self):
                return datetime(2025, 1, 1), datetime(2025, 1, 2)

        config = {
            "granularity": "day",
            "metrics": [
                {"name": "metric_a", "type": "system_metric", "aggregation": "avg"},
                {"name": "metric_b", "type": "system_metric", "aggregation": "sum"},
            ],
        }
        builder = TestSubclass(config)
        results = builder.build_all_queries()
        assert len(results) == 2
        assert "metric_a" in results[0][0]
        assert "metric_b" in results[1][0]
        assert results[0][2]["name"] == "metric_a"
        assert results[1][2]["name"] == "metric_b"

    def test_format_metric_result_basic(self):
        """Verify _format_metric_result produces correct structure with basic data."""
        config = {
            "granularity": "day",
            "metrics": [],
            "breakdowns": [],
        }

        base = DashboardQueryBuilderBase(config)
        # Buckets must use UTC-aware ISO format to match _build_series_data output
        all_buckets = [
            datetime(2025, 1, 1, tzinfo=UTC).isoformat(),
            datetime(2025, 1, 2, tzinfo=UTC).isoformat(),
        ]
        metric_info = {"id": "latency", "name": "latency", "aggregation": "avg"}
        rows = [
            {"time_bucket": datetime(2025, 1, 1), "value": 42.5},
        ]
        result = base._format_metric_result(
            metric_info, rows, all_buckets, {"latency": "ms"}
        )
        assert result["name"] == "latency"
        assert result["unit"] == "ms"
        assert len(result["series"]) == 1
        assert result["series"][0]["name"] == "total"
        assert len(result["series"][0]["data"]) == 2
        assert result["series"][0]["data"][0]["value"] == 42.5

    def test_format_metric_result_with_name_map(self):
        """Verify _format_metric_result resolves breakdown values via name_map."""
        config = {
            "granularity": "day",
            "metrics": [],
            "breakdowns": [{"name": "project"}],
        }
        base = DashboardQueryBuilderBase(config)
        all_buckets = [datetime(2025, 1, 1).isoformat()]
        metric_info = {"id": "latency", "name": "latency", "aggregation": "avg"}
        rows = [
            {
                "time_bucket": datetime(2025, 1, 1),
                "value": 50.0,
                "breakdown_value": "uuid-123",
            },
        ]
        name_map = {"uuid-123": "My Project"}
        result = base._format_metric_result(
            metric_info,
            rows,
            all_buckets,
            {"latency": "ms"},
            name_map=name_map,
            name_map_breakdown="project",
        )
        series_names = [s["name"] for s in result["series"]]
        assert "My Project" in series_names

    def test_format_metric_result_uses_metric_id_for_unit_lookup(self):
        config = {
            "granularity": "day",
            "metrics": [],
            "breakdowns": [],
        }
        base = DashboardQueryBuilderBase(config)
        all_buckets = [datetime(2025, 1, 1).isoformat()]
        metric_info = {"id": "duration", "name": "Duration", "aggregation": "avg"}
        rows = [{"time_bucket": datetime(2025, 1, 1), "value": 42.5}]
        result = base._format_metric_result(
            metric_info, rows, all_buckets, {"duration": "s"}
        )
        assert result["name"] == "Duration"
        assert result["unit"] == "s"


# ===========================================================================
# v2 rewrite routing + invalid-combination handling
# ===========================================================================


def _single_metric_config(metric, breakdowns=None):
    return {
        "project_ids": ["11111111-1111-1111-1111-111111111111"],
        "organization_id": "22222222-2222-2222-2222-222222222222",
        "workspace_id": "33333333-3333-3333-3333-333333333333",
        "allow_sampled": True,
        "granularity": "day",
        "time_range": {"preset": "7D"},
        "metrics": [metric],
        "filters": [],
        "breakdowns": breakdowns or [],
    }


def _fixture_grouped_metric_config():
    return {
        "project_ids": ["11111111-1111-4111-8111-111111111111"],
        "organization_id": "22222222-2222-4222-8222-222222222222",
        "workspace_id": "33333333-3333-4333-8333-333333333333",
        "allow_sampled": False,
        "granularity": "day",
        "time_range": {
            "custom_start": "2026-08-01T00:00:00Z",
            "custom_end": "2026-08-31T00:00:00Z",
        },
        "metrics": [
            {
                "id": f"latency_ms_{aggregation}",
                "name": "latency_ms",
                "type": "custom_attribute",
                "source": "traces",
                "attribute_key": "latency_ms",
                "attribute_type": "number",
                "aggregation": aggregation,
            }
            for aggregation in ("avg", "min", "max", "p25", "p50")
        ],
        "filters": [],
        "breakdowns": [
            {
                "type": "custom_attribute",
                "name": "measurement",
                "source": "traces",
                "attribute_type": "string",
            }
        ],
    }


class TestDashboardV2RewriteRouting:
    @classmethod
    def _run_grouped_dashboard_with_fetches(cls, fetch_side_effect):
        query_config = _fixture_grouped_metric_config()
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
            patch(
                "tracer.views.dashboard._fetch_exact_dashboard_rows",
                fetch_rows,
            ),
        ):
            response = DashboardWidgetViewSet()._execute_ch_query_config(
                query_config,
                workspace,
                _exact_worker=True,
            )
        return response, fetch_rows

    @pytest.mark.unit
    def test_fixture_metric_group_executes_as_one_normal_dashboard_statement(self):
        query_config = _fixture_grouped_metric_config()
        workspace = SimpleNamespace(
            id=query_config["workspace_id"],
            organization_id=query_config["organization_id"],
        )
        query_config = dict(query_config)
        query_config.pop("organization_id")
        query_config.pop("workspace_id")
        calls = []

        class GroupAnalytics:
            def execute_ch_query(self, query, params, *, timeout_ms, settings):
                calls.append((query, dict(params), timeout_ms, dict(settings)))
                data_row = {
                    "time_bucket": params["start_date"],
                    "breakdown_value": "voice",
                    **{
                        f"dashboard_metric_value_{index}": index + 1
                        for index in range(5)
                    },
                }
                return SimpleNamespace(data=[data_row], columns=[])

        project_queryset = MagicMock()
        project_queryset.filter.return_value = project_queryset
        project_queryset.count.return_value = 1
        project_queryset.values_list.return_value = []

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
                return_value=GroupAnalytics(),
            ),
            patch(
                "tracer.views.dashboard.settings.DASHBOARD_TRACE_REPLICA_SHARD_CLUSTER",
                "all-sharded",
            ),
        ):
            response = DashboardWidgetViewSet()._execute_ch_query_config(
                query_config,
                workspace,
            )

        assert response.status_code == 200
        assert len(calls) == 1
        sql, _params, timeout_ms, _settings = calls[0]
        assert "FROM spans AS custom_metric_source FINAL" in sql
        assert "cluster('all-sharded'" not in sql
        assert "modulo(toRelativeDayNum(start_time)" not in sql
        assert "custom_metric_candidate_source" not in sql
        assert sql.count("FROM spans AS custom_metric_source") == 1
        assert sql.count("FROM spans AS custom_metric_source FINAL") == 1
        assert "LIMIT 1 BY" not in sql
        assert timeout_ms <= settings.INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS
        result = response.data["result"]
        assert result["query_complete"] is True
        assert result["query_sampled"] is False
        assert len(result["metrics"]) == 5
        assert result["query_exact"] is True

    def test_group_worker_resource_failure_is_not_retried_past_statement_budget(self):
        failure = MagicMock(
            side_effect=ServerException("private memory detail", code=241)
        )
        with pytest.raises(DashboardExactReadError, match="read budget"):
            self._run_grouped_dashboard_with_fetches(failure)

        failure.assert_called_once()

    def test_fixture_metric_group_shares_one_raw_scan_and_percentile_state(self):
        builder = DashboardQueryBuilderV2(_fixture_grouped_metric_config())

        plan = builder.build_raw_metric_group_query(
            replica_shard_cluster="all-sharded",
            replica_shard_count=3,
        )
        assert plan is not None
        assert len(plan.metrics) == 5
        assert plan.has_breakdown is True
        assert plan.sql.count("cluster('all-sharded'") == 1
        assert "FINAL" not in plan.sql
        assert "dashboard_physical_guard" not in plan.sql
        assert "quantilesExact(0.25, 0.5)" in plan.sql
        assert "modulo(toRelativeDayNum(start_time)" in plan.sql
        assert plan.params["dashboard_replica_shard_count"] == 3

    def test_fixture_metric_group_restores_the_existing_per_metric_result_shape(self):
        builder = DashboardQueryBuilderV2(_fixture_grouped_metric_config())
        plan = builder.build_raw_metric_group_query(
            replica_shard_cluster="all-sharded",
            replica_shard_count=3,
        )
        assert plan is not None
        data_row = {
            "time_bucket": datetime(2026, 8, 1, tzinfo=UTC),
            "breakdown_value": "voice",
            **{column: index + 10 for index, column in enumerate(plan.value_columns)},
        }

        complete, metric_results = builder.metric_group_results(
            plan,
            [data_row],
        )

        assert complete is True
        assert len(metric_results) == 5
        assert [rows[0]["value"] for _metric, rows in metric_results] == [
            10,
            11,
            12,
            13,
            14,
        ]
        assert all(
            rows[0]["breakdown_value"] == "voice" for _metric, rows in metric_results
        )
        assert all(metric["query_complete"] is True for metric, _rows in metric_results)
        assert all(metric["query_sampled"] is False for metric, _rows in metric_results)

    def test_metric_group_fails_closed_for_per_metric_filter_differences(self):
        config = _fixture_grouped_metric_config()
        config["metrics"][1]["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "status",
                "operator": "equal_to",
                "value": "OK",
            }
        ]

        assert (
            DashboardQueryBuilderV2(config).build_compatible_metric_group_query(
                latest_state=False
            )
            is None
        )

    def test_metric_group_rejects_an_untrusted_replica_cluster_name(self):
        builder = DashboardQueryBuilderV2(_fixture_grouped_metric_config())

        with pytest.raises(ValueError, match="replica-shard cluster"):
            builder.build_raw_metric_group_query(
                replica_shard_cluster="all-sharded'); DROP TABLE spans; --",
                replica_shard_count=3,
            )

    def test_system_metric_rewritten_to_v2_columns(self):
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        )
        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        assert "is_deleted" in sql
        assert "_peerdb_is_deleted" not in sql
        assert "FROM spans FINAL" not in sql
        assert "use_skip_indexes_if_final = 0" in sql
        assert "use_skip_indexes_if_final = 1" not in sql

    def test_bounded_legacy_filter_subqueries_preserve_legacy_cdc_columns(self):
        eval_uuid = str(uuid.uuid4())
        annotation_uuid = str(uuid.uuid4())
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        )
        config["time_range"] = {
            "custom_start": "2026-01-01T00:00:00Z",
            "custom_end": "2026-07-01T00:00:00Z",
        }
        config["filters"] = [
            {
                "metric_type": "eval_metric",
                "metric_name": eval_uuid,
                "operator": "greater_than",
                "value": "0.5",
                "output_type": "SCORE",
            },
            {
                "metric_type": "annotation_metric",
                "metric_name": annotation_uuid,
                "operator": "greater_than",
                "value": "0.5",
            },
        ]

        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert "usage_apicalllog FINAL" not in sql
        assert "usage_s_eval_filter_scan_0.created_at >= %(start_date)s" in compact_sql
        assert "usage_s_eval_filter_scan_0.created_at < %(end_date)s" in compact_sql
        assert "usage_s_eval_filter_scan_0._peerdb_version" in sql
        assert "usage_s_eval_filter_latest_0._peerdb_is_deleted = 0" in sql
        assert "usage_s_eval_filter_scan_0._version" not in sql
        assert "usage_s_eval_filter_latest_0.is_deleted" not in sql

        assert (
            "FROM model_hub_score AS annotation_s_filter_1 FINAL PREWHERE"
            in compact_sql
        )
        assert "annotation_s_filter_1.created_at >= %(start_date)s" in compact_sql
        assert "annotation_s_filter_1.created_at < %(end_date)s" in compact_sql
        assert "annotation_s_filter_1._peerdb_is_deleted = 0" in sql
        assert "annotation_s_filter_1.is_deleted" not in sql

        # The same rewrite must still target the CH25 spans source.
        assert "is_deleted = 0" in sql
        assert "use_skip_indexes_if_final = 0" in sql

    def test_settings_appended_exactly_once(self):
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        )
        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        assert sql.count("use_skip_indexes_if_final") == 1
        assert sql.count("SETTINGS") == 1

    def test_annotation_breakdown_uses_ch25_spans_start_time_partition(self):
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            },
            breakdowns=[
                {
                    "name": "44444444-4444-4444-4444-444444444444",
                    "type": "annotation_metric",
                    "output_type": "text",
                }
            ],
        )

        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "FROM model_hub_score AS ann0_score" in sql
        assert "ann0.project_id = s.project_id AND ann0.trace_id = s.trace_id" in sql
        assert "s.start_time >= %(start_date)s" in sql
        assert "s.start_time < %(end_date)s" in sql
        assert "s.created_at >=" not in sql
        assert " AND created_at >= %(start_date)s" not in sql
        assert "ann0_score._peerdb_is_deleted" in sql
        assert "tupleElement(score_state, 9) = 0" in sql
        assert "ann0_score.is_deleted" not in sql

    @pytest.mark.parametrize("mode", ["legacy", "v2-physical", "v2-latest"])
    def test_eval_breakdown_join_keys_on_project_and_trace_in_every_builder(self, mode):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            },
            breakdowns=[
                {
                    "name": "44444444-4444-4444-4444-444444444444",
                    "type": "eval_metric",
                    "output_type": "SCORE",
                }
            ],
        )
        if mode == "legacy":
            sql, _, _ = DashboardQueryBuilder(config).build_all_queries()[0]
        else:
            sql, _, _ = _build_v2_metric_for_snapshot_mode(
                config, latest_state=mode == "v2-latest"
            )

        assert (
            "AS ev0 ON ev0.eval_project_id = s.project_id "
            "AND ev0.eval_trace_id = s.trace_id "
        ) in sql
        assert "FROM usage_apicalllog AS usage_ev0_scan PREWHERE " in sql
        assert "usage_apicalllog AS usage_ev0_scan FINAL" not in sql
        assert (
            "AND usage_ev0_scan.created_at >= %(start_date)s " in sql
            or "AND usage_ev0_scan.created_at >= fromUnixTimestamp64Micro(%(start_date_exact_us)s, 'UTC') "
            in sql
        )
        assert "usage_ev0_scan.created_at <" not in sql
        assert (
            "ORDER BY usage_ev0_scan._peerdb_version DESC "
            "LIMIT 1 BY usage_ev0_scan.id) AS usage_ev0_latest "
        ) in sql
        # The usage table keeps its CDC column names under the v2 rewrite.
        assert "WHERE usage_ev0_latest._peerdb_is_deleted = 0 " in sql
        assert "usage_ev0_scan.is_deleted" not in sql
        assert "usage_ev0_latest.is_deleted" not in sql
        assert "ev0.is_deleted" not in sql

    @pytest.mark.parametrize("mode", ["legacy", "v2-physical", "v2-latest"])
    @pytest.mark.parametrize("placement", ["global", "per-metric"])
    @pytest.mark.parametrize("filter_type", ["annotation_metric", "eval_metric"])
    @pytest.mark.parametrize("breakdown_type", ["annotation_metric", "eval_metric"])
    def test_annotation_breakdown_qualifies_only_outer_filter_reference(
        self, mode, placement, filter_type, breakdown_type
    ):
        label_id = "44444444-4444-4444-4444-444444444444"
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            },
            breakdowns=[
                {
                    "name": label_id,
                    "type": breakdown_type,
                    "output_type": (
                        "numeric" if breakdown_type == "annotation_metric" else "SCORE"
                    ),
                }
            ],
        )
        conditions = [
            {
                "metric_type": filter_type,
                "metric_name": label_id,
                "operator": "equal_to",
                "value": 25,
                "output_type": (
                    "numeric" if filter_type == "annotation_metric" else "SCORE"
                ),
            }
        ]
        target = config if placement == "global" else config["metrics"][0]
        target["filters"] = conditions
        if mode == "legacy":
            sql, params, _ = DashboardQueryBuilder(config).build_all_queries()[0]
        else:
            sql, params, _ = _build_v2_metric_for_snapshot_mode(
                config, latest_state=mode == "v2-latest"
            )
        compact_sql = " ".join(sql.split())

        assert "AS s.trace_id" not in sql
        assert "AS s.project_id" not in sql
        assert "(s.project_id, s.trace_id) IN (" in sql
        assert "s.project_id IN %(project_ids)s" in sql
        assert "s.start_time >= %(start_date)s" in sql
        assert "s.start_time < %(end_date)s" in sql
        assert params["project_ids"] == config["project_ids"]
        assert params["s_0_val"] == 25
        if filter_type == "annotation_metric":
            assert "annotation_s_filter_0.trace_id AS trace_id" in compact_sql
            assert (
                "annotation_s_filter_0.tracer_project_id AS tracer_project_id"
                in compact_sql
            )
            assert "annotation_s_filter_0._peerdb_is_deleted = 0" in sql
            assert "annotation_s_filter_0.created_at >= %(start_date)s" in sql
            assert "annotation_s_filter_0.created_at < %(end_date)s" in sql
            assert params["s_ann_org_id_0"] == config["organization_id"]
            if mode != "legacy":
                assert (
                    "SELECT DISTINCT direct_candidate.trace_id AS trace_id"
                    in compact_sql
                )
                assert "trace_project_scan.id AS trace_id" in compact_sql
                assert "GROUP BY GROUPING SETS" in compact_sql
                assert (
                    "HAVING argMax(trace_project_scan.is_deleted, "
                    "trace_project_scan._version) = 0"
                ) in compact_sql
                assert "OR uniqExact(trace_project_scan.project_id) = 1" in compact_sql
                assert (
                    "project_scoped_trace.owner_project_id AS project_id" in compact_sql
                )
            else:
                assert (
                    "dictHas('trace_dict', direct_annotation.trace_id)" in compact_sql
                )
                assert (
                    "AS project_id, toString(direct_annotation.trace_id) AS trace_id"
                    in compact_sql
                )
                assert (
                    "'trace_dict', 'project_id', direct_annotation.trace_id"
                    in compact_sql
                )
        else:
            latest = "usage_s_eval_filter_latest_0"
            assert f"SELECT {latest}.eval_project_id, {latest}.eval_trace_id" in sql
            assert "usage_s_eval_filter_scan_0._peerdb_version DESC" in sql
            assert "LIMIT 1 BY usage_s_eval_filter_scan_0.id" in sql
            assert "usage_s_eval_filter_latest_0._peerdb_is_deleted = 0" in sql
            assert params["s_scope_id_0"] == config["workspace_id"]

    @pytest.mark.parametrize("mode", ["legacy", "v2-physical", "v2-latest"])
    def test_joined_mixed_membership_keeps_inner_aliases_and_quoted_text(self, mode):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
                "filters": [
                    {
                        "metric_type": "annotation_metric",
                        "metric_name": "44444444-4444-4444-4444-444444444444",
                        "output_type": "text",
                        "operator": "contains",
                        "value": ["trace_id", "start_time"],
                    }
                ],
            },
            breakdowns=[
                {
                    "name": "44444444-4444-4444-4444-444444444444",
                    "type": "annotation_metric",
                    "output_type": "text",
                }
            ],
        )
        config["filters"] = [
            {
                "metric_type": "eval_metric",
                "metric_name": "55555555-5555-4555-8555-555555555555",
                "output_type": "SCORE",
                "operator": "greater_than",
                "value": 0.5,
            }
        ]
        config["time_range"] = {
            "custom_start": "2026-09-01T00:00:00Z",
            "custom_end": "2026-09-02T00:00:00Z",
        }
        if mode == "legacy":
            sql, params, _ = DashboardQueryBuilder(config).build_all_queries()[0]
        else:
            sql, params, _ = _build_v2_metric_for_snapshot_mode(
                config, latest_state=mode == "v2-latest"
            )
        compact_sql = " ".join(sql.split())

        assert "s.trace_id IN (" not in compact_sql
        assert compact_sql.count("(s.project_id, s.trace_id) IN (") == 2
        assert "s.project_id IN %(project_ids)s" in sql
        assert "s.start_time >= %(start_date)s" in sql
        assert "s.start_time < %(end_date)s" in sql
        assert "FROM model_hub_score AS ann0_score" in sql
        assert "ann0.project_id = s.project_id AND ann0.trace_id = s.trace_id" in sql
        assert "JSONExtract(ann0_subject.value, 'text', 'Nullable(String)')" in sql
        assert "ann0_score._peerdb_is_deleted" in sql
        assert "tupleElement(score_state, 9) = 0" in sql
        assert "ann0_score.deleted" in sql
        assert "tupleElement(score_state, 8) = 0" in sql
        assert "AS s.trace_id" not in sql
        assert "AS s.project_id" not in sql
        assert "annotation_s_filter_1.trace_id AS trace_id" in compact_sql
        assert (
            "SELECT DISTINCT annotation_membership.project_id, "
            "annotation_membership.trace_id"
        ) in compact_sql
        assert "annotation_s_span_filter_latest_1.identity_count = 1" in sql
        assert (
            "tupleElement( annotation_s_span_filter_latest_1.latest_state, 2 ) = 0"
            in compact_sql
        )
        assert (
            "usage_s_eval_filter_scan_0.workspace_id = toUUID(%(s_scope_id_0)s)" in sql
        )
        assert "usage_s_eval_filter_scan_0.source_id = %(s_eval_id_0)s" in sql
        assert "usage_s_eval_filter_scan_0._peerdb_version DESC" in sql
        assert "LIMIT 1 BY usage_s_eval_filter_scan_0.id" in sql
        assert "usage_s_eval_filter_latest_0._peerdb_is_deleted = 0" in sql
        assert "usage_s_eval_filter_latest_0.deleted = 0" in sql
        assert "usage_s_eval_filter_latest_0.status = 'success'" in sql
        assert "usage_s_eval_filter_latest_0.eval_score > %(s_0_val)s" in sql
        assert (
            "annotation_s_filter_1.label_id = toUUID(%(s_label_id_1)s)" in compact_sql
        )
        assert (
            "annotation_s_filter_1.organization_id = toUUID(%(s_ann_org_id_1)s)"
            in compact_sql
        )
        for alias in ("usage_s_eval_filter_scan_0", "annotation_s_filter_1"):
            assert f"{alias}.created_at >= %(start_date)s" in sql
            assert f"{alias}.created_at < %(end_date)s" in sql
        assert "annotation_s_filter_1._peerdb_is_deleted = 0" in sql
        assert "annotation_s_filter_1.deleted = 0" in sql
        assert params["project_ids"] == ["11111111-1111-1111-1111-111111111111"]
        assert params["s_scope_id_0"] == "33333333-3333-3333-3333-333333333333"
        assert params["s_ann_org_id_1"] == "22222222-2222-2222-2222-222222222222"
        assert params["s_eval_id_0"] == "55555555-5555-4555-8555-555555555555"
        assert params["s_label_id_1"] == "44444444-4444-4444-4444-444444444444"
        assert params["_ann_bd_label_0"] == "44444444-4444-4444-4444-444444444444"
        assert params["s_0_val"] == 0.5
        assert params["s_1_val"] == ["trace_id", "start_time"]
        assert params["start_date"] == datetime(2026, 9, 1, tzinfo=UTC)
        assert params["end_date"] == datetime(2026, 9, 2, tzinfo=UTC)
        # Bind with the real driver, but never send SQL to a service. Expected
        # quoted data is literal, not produced by the alias-prefix helper.
        bound_sql = " ".join(finalize_query(sql, params).split())
        assert (
            "JSONExtract(annotation_s_filter_1.value, 'text', 'Nullable(String)') "
            "IN ['trace_id', 'start_time']" in bound_sql
        )
        assert "'s.trace_id'" not in bound_sql
        assert "'s.start_time'" not in bound_sql

    @pytest.mark.parametrize("mode", ["legacy", "v2-physical", "v2-latest"])
    def test_flat_mixed_membership_keeps_unqualified_outer_reference(self, mode):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
                "filters": [
                    {
                        "metric_type": "annotation_metric",
                        "metric_name": "44444444-4444-4444-4444-444444444444",
                        "output_type": "text",
                        "operator": "contains",
                        "value": ["trace_id", "start_time"],
                    }
                ],
            }
        )
        config["filters"] = [
            {
                "metric_type": "eval_metric",
                "metric_name": "55555555-5555-4555-8555-555555555555",
                "output_type": "SCORE",
                "operator": "greater_than",
                "value": 0.5,
            }
        ]
        config["time_range"] = {
            "custom_start": "2026-09-01T00:00:00Z",
            "custom_end": "2026-09-02T00:00:00Z",
        }
        if mode == "legacy":
            sql, params, _ = DashboardQueryBuilder(config).build_all_queries()[0]
        else:
            sql, params, _ = _build_v2_metric_for_snapshot_mode(
                config, latest_state=mode == "v2-latest"
            )
        compact_sql = " ".join(sql.split())

        assert " AND trace_id IN (" not in compact_sql
        assert compact_sql.count(" AND (project_id, trace_id) IN (") == 2
        assert "s.trace_id IN (" not in sql
        assert "LEFT JOIN model_hub_score AS ann0" not in sql
        assert "FROM model_hub_score AS ann0_score" not in sql
        assert "breakdown_value" not in sql
        assert "toStartOfDay(start_time) AS time_bucket" in sql
        assert "WHERE project_id IN %(project_ids)s" in compact_sql
        assert " AND start_time >= %(start_date)s" in compact_sql
        assert " AND start_time < %(end_date)s" in compact_sql
        assert "AS s.trace_id" not in sql
        assert "AS s.project_id" not in sql
        assert "annotation_s_filter_1.trace_id AS trace_id" in compact_sql
        assert (
            "SELECT DISTINCT annotation_membership.project_id, "
            "annotation_membership.trace_id"
        ) in compact_sql
        assert "annotation_s_span_filter_latest_1.identity_count = 1" in sql
        assert (
            "tupleElement( annotation_s_span_filter_latest_1.latest_state, 2 ) = 0"
            in compact_sql
        )
        for alias in ("usage_s_eval_filter_scan_0", "annotation_s_filter_1"):
            assert f"{alias}.created_at >= %(start_date)s" in sql
            assert f"{alias}.created_at < %(end_date)s" in sql
        assert "usage_s_eval_filter_scan_0._peerdb_version DESC" in sql
        assert "LIMIT 1 BY usage_s_eval_filter_scan_0.id" in sql
        assert "usage_s_eval_filter_latest_0._peerdb_is_deleted = 0" in sql
        assert "usage_s_eval_filter_latest_0.deleted = 0" in sql
        assert "usage_s_eval_filter_latest_0.status = 'success'" in sql
        assert "annotation_s_filter_1._peerdb_is_deleted = 0" in sql
        assert "annotation_s_filter_1.deleted = 0" in sql
        assert params["project_ids"] == ["11111111-1111-1111-1111-111111111111"]
        assert params["s_scope_id_0"] == "33333333-3333-3333-3333-333333333333"
        assert params["s_ann_org_id_1"] == "22222222-2222-2222-2222-222222222222"
        assert params["s_eval_id_0"] == "55555555-5555-4555-8555-555555555555"
        assert params["s_label_id_1"] == "44444444-4444-4444-4444-444444444444"
        assert "_ann_bd_label_0" not in params
        assert params["s_0_val"] == 0.5
        assert params["s_1_val"] == ["trace_id", "start_time"]
        assert params["start_date"] == datetime(2026, 9, 1, tzinfo=UTC)
        assert params["end_date"] == datetime(2026, 9, 2, tzinfo=UTC)
        bound_sql = " ".join(finalize_query(sql, params).split())
        assert (
            "JSONExtract(annotation_s_filter_1.value, 'text', 'Nullable(String)') "
            "IN ['trace_id', 'start_time']" in bound_sql
        )
        assert "'s.trace_id'" not in bound_sql
        assert "'s.start_time'" not in bound_sql

    def test_annotation_metric_uses_bounded_direct_latest_live_trace_scope(self):
        config = _single_metric_config(
            {
                "id": "44444444-4444-4444-4444-444444444444",
                "name": "quality",
                "type": "annotation_metric",
                "label_id": "44444444-4444-4444-4444-444444444444",
                "output_type": "text",
                "aggregation": "count",
            }
        )

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert "trace_dict" not in sql
        assert "FROM traces AS trace_project_scan" in compact_sql
        assert "AND trace_project_scan.id IN ( SELECT DISTINCT" in compact_sql
        assert "FROM model_hub_score AS annotation_trace_candidate" in compact_sql
        assert (
            "annotation_trace_candidate.organization_id = "
            "toUUID(%(annotation_organization_id)s)"
        ) in compact_sql
        assert (
            "annotation_trace_candidate.label_id = toUUID(%(annotation_label_id)s)"
        ) in compact_sql
        assert "annotation_trace_candidate.created_at >= %(start_date)s" in compact_sql
        assert "annotation_trace_candidate.created_at < %(end_date)s" in compact_sql
        assert (
            "PREWHERE trace_project_scan.project_id IN %(project_ids)s" in compact_sql
        )
        assert (
            "HAVING argMax(trace_project_scan.is_deleted, trace_project_scan._version) = 0"
            in compact_sql
        )
        assert "GROUP BY GROUPING SETS" in compact_sql
        assert "OR uniqExact(trace_project_scan.project_id) = 1" in compact_sql
        assert (
            "ON annotation_trace_project.trace_id = a.trace_id AND "
            "annotation_trace_project.recorded_project_id = "
            "ifNull(a.tracer_project_id, toUUID('00000000-0000-0000-0000-000000000000'))"
            in compact_sql
        )
        assert "ifNull(annotation_trace_project.matched, 0) = 1" in compact_sql
        assert "FROM model_hub_score AS annotation_span_candidate" in compact_sql
        assert (
            "annotation_span_candidate.organization_id = "
            "toUUID(%(annotation_organization_id)s)"
        ) in compact_sql
        assert (
            "annotation_span_candidate.label_id = toUUID(%(annotation_label_id)s)"
        ) in compact_sql
        assert "annotation_span_candidate.created_at >= %(start_date)s" in compact_sql
        assert "annotation_span_candidate.created_at < %(end_date)s" in compact_sql
        assert (
            "PREWHERE annotation_span_scan.project_id IN %(project_ids)s" in compact_sql
        )
        assert "WHERE annotation_span_scan.id IN (" in compact_sql
        assert (
            "uniqExact( tuple( annotation_span_scan.project_id, "
            "annotation_span_scan.trace_id ) ) AS identity_count"
        ) in compact_sql
        assert "annotation_span_latest.identity_count = 1" in compact_sql
        assert "a.trace_id IN (" not in compact_sql
        assert params["annotation_organization_id"] == config["organization_id"]

    def test_annotation_metric_applies_global_and_metric_span_filters_bounded(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "column_id": "routing",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "map",
                        "filter_op": "contains",
                        "filter_value": {"tier": "gold"},
                    },
                },
                {
                    "column_id": "status",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "ERROR",
                    },
                },
            ],
        }
        config = _normalize_dashboard_query_filters(
            {
                **_single_metric_config(metric),
                "filters": [
                    {
                        "column_id": "is_final",
                        "filter_config": {
                            "col_type": "SPAN_ATTRIBUTE",
                            "filter_type": "boolean",
                            "filter_op": "equals",
                            "filter_value": True,
                        },
                    }
                ],
            }
        )

        sql, params, _ = _build_v2_metric_for_snapshot_mode(
            config,
            latest_state=True,
        )
        compact_sql = " ".join(sql.split())

        assert "AS annotation_subject_span" in compact_sql
        assert "AS annotation_subject_candidate" in compact_sql
        assert "dashboard_filter_candidate_identities AS" in compact_sql
        assert "SELECT DISTINCT s.trace_id FROM spans AS s FINAL" not in compact_sql
        assert "LEFT JOIN ( SELECT * FROM spans AS s FINAL" not in compact_sql
        assert ") AS s WHERE s.project_id IN %(project_ids)s" in compact_sql
        assert "HAVING max(dashboard_replay_source._version)" in compact_sql
        assert "LIMIT 1 BY" not in compact_sql
        assert "PREWHERE s.project_id IN %(project_ids)s" not in compact_sql
        assert "s.trace_id IN (" in compact_sql
        assert "(s.parent_span_id IS NULL OR s.parent_span_id = '')" in compact_sql
        assert "s.is_deleted = 0" in compact_sql
        assert "mapContains(s.attrs_bool" in compact_sql
        assert "JSONExtractRaw(s.attributes_extra" in compact_sql
        assert "s.status = %(_ann_span_filter_2_value)s" in compact_sql
        assert params["_ann_span_filter_2_value"] == "ERROR"
        assert params["latest_filter_key_0"] == "is_final"
        assert params["latest_filter_key_1"] == "routing"

    @pytest.mark.parametrize("latest_state", [False, True])
    def test_annotation_project_filter_places_prewhere_only_on_physical_source(
        self, latest_state
    ):
        label_id = "44444444-4444-4444-4444-444444444444"
        config = _single_metric_config(
            {
                "id": label_id,
                "name": "quality",
                "type": "annotation_metric",
                "label_id": label_id,
                "output_type": "numeric",
                "aggregation": "avg",
            }
        )
        config["filters"] = [
            {
                "column_id": "project",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": config["project_ids"],
                },
            }
        ]
        config = _normalize_dashboard_query_filters(config)
        sql, params, _ = _build_v2_metric_for_snapshot_mode(
            config, latest_state=latest_state
        )
        compact_sql = " ".join(sql.split())
        assert ") AS s PREWHERE" not in compact_sql
        if latest_state:
            assert "FROM spans AS finalized FINAL PREWHERE" in compact_sql
            assert "arrayJoin([finalized.start_time]) AS start_time" in compact_sql
            assert ") AS s WHERE s.project_id IN %(project_ids)s" in compact_sql
        else:
            assert (
                "FROM spans AS s PREWHERE s.project_id IN %(project_ids)s"
                in compact_sql
            )
        assert "AND s.trace_id IN (" in compact_sql
        assert "(s.parent_span_id IS NULL OR s.parent_span_id = '')" in compact_sql
        assert "s.is_deleted = 0" in compact_sql
        assert "toString(s.project_id) IN %(_ann_span_filter_0_value)s" in compact_sql
        assert params["_ann_span_filter_0_value"] == config["project_ids"]
        assert params["annotation_organization_id"] == config["organization_id"]

    def test_annotation_system_string_filter_keeps_numeric_value_as_string(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "status",
                    "operator": "equal_to",
                    "value": "123",
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(
            _single_metric_config(metric)
        ).build_all_queries()[0]

        assert "s.status = %(_ann_span_filter_0_value)s" in sql
        assert params["_ann_span_filter_0_value"] == "123"
        assert isinstance(params["_ann_span_filter_0_value"], str)

    @pytest.mark.parametrize(
        "operator, null_test", [("is_set", "IS NOT NULL"), ("is_not_set", "IS NULL")]
    )
    @pytest.mark.parametrize(
        "metric_name, expression_marker",
        [
            (
                "time_to_first_token",
                "mapContains(s.attrs_number, 'gen_ai.server.time_to_first_token')",
            ),
            ("agent_talk_percentage", "isFinite("),
        ],
    )
    def test_annotation_null_absent_presence_filter_tests_null(
        self, metric_name, expression_marker, operator, null_test
    ):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": metric_name,
                    "operator": operator,
                }
            ],
        }

        sql, _, _ = DashboardQueryBuilderV2(
            _single_metric_config(metric)
        ).build_all_queries()[0]

        assert expression_marker in sql
        assert f", null) {null_test}" in sql
        assert ", null) != ''" not in sql

    @pytest.mark.parametrize(
        "builder_cls,trace_project",
        [
            (DashboardQueryBuilder, "dictGet('trace_dict', 'project_id', a.trace_id)"),
            (DashboardQueryBuilderV2, "annotation_trace_project.owner_project_id"),
        ],
    )
    def test_annotation_metric_applies_bounded_eval_and_annotation_filters(
        self, builder_cls, trace_project
    ):
        label_id = "44444444-4444-4444-4444-444444444444"
        eval_id = "55555555-5555-4555-8555-555555555555"
        other_label_id = "66666666-6666-4666-8666-666666666666"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "annotation_metric",
                    "metric_name": other_label_id,
                    "operator": "greater_than",
                    "value": 0.2,
                }
            ],
        }
        config = _single_metric_config(metric)
        config["filters"] = [
            {
                "metric_type": "eval_metric",
                "metric_name": eval_id,
                "operator": "greater_than",
                "value": 0.5,
                "output_type": "SCORE",
            }
        ]

        sql, params, _ = builder_cls(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        subject_expr = (
            "if(a.trace_id IS NOT NULL, toString(a.trace_id), "
            "annotation_subject_span.trace_id)"
        )
        project_expr = (
            "ifNull(nullIf(a.tracer_project_id, toUUID('00000000-0000-0000-0000-000000000000')), "
            f"if(a.trace_id IS NOT NULL, {trace_project}, annotation_subject_span.project_id))"
        )
        assert compact_sql.count(f"({project_expr}, {subject_expr}) IN (") == 2
        assert f"AND {subject_expr} IN (" not in compact_sql
        assert "FROM usage_apicalllog AS usage_ann_metric_eval_filter_scan_0" in sql
        assert "FROM model_hub_score AS annotation_ann_metric_filter_1 FINAL" in sql
        assert "created_at >= %(start_date)s" in sql
        assert "created_at < %(end_date)s" in sql
        assert params["ann_metric_eval_id_0"] == eval_id
        assert params["ann_metric_label_id_1"] == other_label_id

    def test_annotation_metric_eval_presence_needs_no_numeric_operand(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        eval_id = "55555555-5555-4555-8555-555555555555"
        config = _single_metric_config(
            {
                "id": label_id,
                "name": "quality",
                "type": "annotation_metric",
                "label_id": label_id,
                "output_type": "text",
                "aggregation": "count",
            }
        )
        config["filters"] = [
            {
                "metric_type": "eval_metric",
                "metric_name": eval_id,
                "operator": "is_set",
                "value": None,
                "output_type": "SCORE",
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "usage_ann_metric_eval_filter_latest_0.config" in sql
        assert "ann_metric_0_val" not in params

    def test_annotation_metric_numeric_range_keeps_typed_bounds(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        other_label_id = "66666666-6666-4666-8666-666666666666"
        config = _single_metric_config(
            {
                "id": label_id,
                "name": "quality",
                "type": "annotation_metric",
                "label_id": label_id,
                "output_type": "text",
                "aggregation": "count",
            }
        )
        config["filters"] = [
            {
                "metric_type": "annotation_metric",
                "metric_name": other_label_id,
                "operator": "between",
                "value": [0.2, 0.8],
                "output_type": "numeric",
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "BETWEEN %(ann_metric_0_val_low)s AND %(ann_metric_0_val_high)s" in sql
        assert params["ann_metric_0_val_low"] == 0.2
        assert params["ann_metric_0_val_high"] == 0.8
        assert "ann_metric_0_val" not in params

    def test_v1_annotation_system_filter_uses_string_safe_root_expression(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "session",
                    "operator": "equal_to",
                    "value": "customer-session",
                }
            ],
        }
        config = _single_metric_config(metric)

        sql, params = DashboardQueryBuilder(config).build_metric_query(metric)
        compact_sql = " ".join(sql.split())

        assert "FROM spans AS s FINAL" in compact_sql
        assert "toString(s.trace_session_id) = %(_ann_span_filter_0_value)s" in (
            compact_sql
        )
        assert "(s.parent_span_id IS NULL OR s.parent_span_id = '')" in compact_sql
        assert params["_ann_span_filter_0_value"] == "customer-session"

    def test_v2_annotation_id_remap_filter_fails_closed(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "session",
                    "operator": "equal_to",
                    "value": "customer-session",
                }
            ],
        }
        config = _single_metric_config(metric)

        with pytest.raises(
            InvalidMetricCombinationError,
            match="Resolved user/session filters are not supported",
        ):
            DashboardQueryBuilderV2(config).build_metric_query(metric)

    def test_v2_annotation_project_filter_uses_ui_source_and_string_expression(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        project_id = "11111111-1111-4111-8111-111111111111"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "system_metric",
                    "metric_name": "project",
                    "operator": "equal_to",
                    "value": project_id,
                    "source": "all",
                }
            ],
        }
        config = _single_metric_config(metric)

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert "FROM spans AS s FINAL" not in compact_sql
        assert "FROM spans AS s" in compact_sql
        assert "toString(s.project_id) = %(_ann_span_filter_0_value)s" in compact_sql
        assert params["_ann_span_filter_0_value"] == project_id

    def test_annotation_eval_choice_filter_uses_string_output_and_ui_source(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        eval_id = "55555555-5555-4555-8555-555555555555"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
        }
        config = _single_metric_config(metric)
        config["filters"] = [
            {
                "metric_type": "eval_metric",
                "metric_name": eval_id,
                "operator": "equal_to",
                "value": "Approved",
                "output_type": "CHOICES",
                "source": "all",
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "usage_ann_metric_eval_filter_latest_0.eval_output_str =" in sql
        assert params["ann_metric_0_val"] == "Approved"

    def test_annotation_categorical_membership_filter_uses_string_value(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "annotation_metric",
                    "metric_name": "66666666-6666-4666-8666-666666666666",
                    "operator": "equal_to",
                    "value": "Approved",
                    "output_type": "categorical",
                    "source": "both",
                }
            ],
        }
        config = _single_metric_config(metric)

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert (
            "notEmpty(JSONExtract(annotation_ann_metric_filter_0.value, 'selected', "
            "'Array(String)')) AND has(JSONExtract("
        ) in " ".join(sql.split())
        assert params["ann_metric_0_val"] == "Approved"

    def test_annotation_text_contains_filter_escapes_like_value(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "annotation_metric",
                    "metric_name": "66666666-6666-4666-8666-666666666666",
                    "operator": "str_contains",
                    "value": "50%_done",
                    "output_type": "text",
                    "source": "both",
                }
            ],
        }
        config = _single_metric_config(metric)

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert (
            "JSONExtract(annotation_ann_metric_filter_0.value, 'text', "
            "'Nullable(String)') LIKE %(ann_metric_0_val)s"
        ) in " ".join(sql.split())
        assert params["ann_metric_0_val"] == r"%50\%\_done%"

    def test_annotation_categorical_negative_requires_a_stored_selection(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "annotation_metric",
                    "metric_name": "66666666-6666-4666-8666-666666666666",
                    "operator": "not_equal_to",
                    "value": "Rejected",
                    "output_type": "categorical",
                    "source": "both",
                }
            ],
        }

        sql, _, _ = DashboardQueryBuilderV2(
            _single_metric_config(metric)
        ).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert "notEmpty(JSONExtract(" in compact_sql
        assert "AND NOT has(JSONExtract(" in compact_sql

    def test_annotation_categorical_contains_uses_array_overlap(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "annotation_metric",
                    "metric_name": "66666666-6666-4666-8666-666666666666",
                    "operator": "contains",
                    "value": ["Approved", "Escalated"],
                    "output_type": "categorical",
                    "source": "both",
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(
            _single_metric_config(metric)
        ).build_all_queries()[0]

        assert "hasAny(JSONExtract(" in " ".join(sql.split())
        assert params["ann_metric_0_val"] == ["Approved", "Escalated"]

        metric["filters"][0].update({"operator": "str_contains", "value": "Approved"})
        exact_sql, exact_params, _ = DashboardQueryBuilderV2(
            _single_metric_config(metric)
        ).build_all_queries()[0]
        compact_exact_sql = " ".join(exact_sql.split())
        assert "notEmpty(JSONExtract(" in compact_exact_sql
        assert "AND has(JSONExtract(" in compact_exact_sql
        assert " LIKE " not in compact_exact_sql
        assert exact_params["ann_metric_0_val"] == "Approved"

    def test_annotation_thumbs_filter_normalizes_ui_tokens(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "annotation_metric",
                    "metric_name": "66666666-6666-4666-8666-666666666666",
                    "operator": "contains",
                    "value": ["Thumbs Up", "thumbs_down"],
                    "output_type": "thumbs_up_down",
                    "source": "both",
                }
            ],
        }

        sql, params, _ = DashboardQueryBuilderV2(
            _single_metric_config(metric)
        ).build_all_queries()[0]

        from tracer.services.clickhouse.query_builders.filters import (
            thumbs_vote_sql_expr,
        )

        vote = thumbs_vote_sql_expr("annotation_ann_metric_filter_0.value")
        assert (
            f"{vote} IN ('up', 'down') AND {vote} IN %(ann_metric_0_val)s"
        ) in " ".join(sql.split())
        assert params["ann_metric_0_val"] == ["up", "down"]

    def test_annotation_membership_maps_observation_rows_without_fanout(self):
        label_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": label_id,
            "name": "quality",
            "type": "annotation_metric",
            "label_id": label_id,
            "output_type": "text",
            "aggregation": "count",
            "filters": [
                {
                    "metric_type": "annotation_metric",
                    "metric_name": "66666666-6666-4666-8666-666666666666",
                    "operator": "equal_to",
                    "value": "Approved",
                    "output_type": "categorical",
                    "source": "both",
                }
            ],
        }

        sql, _, _ = DashboardQueryBuilderV2(
            _single_metric_config(metric)
        ).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert "WITH annotation_ann_metric_candidates_0 AS" in compact_sql
        assert "observation_span_id AS observation_span_id" in compact_sql
        assert "UNION ALL" in compact_sql
        assert (
            "SELECT DISTINCT annotation_membership.project_id, "
            "annotation_membership.trace_id"
        ) in compact_sql
        assert "annotation_ann_metric_span_filter_latest_0.identity_count = 1" in (
            compact_sql
        )
        assert "GROUP BY GROUPING SETS" in compact_sql
        assert "OR uniqExact(trace_project_scan.project_id) = 1" in compact_sql
        assert "project_scoped_trace.owner_project_id AS project_id" in compact_sql

    def test_v1_annotation_metric_preserves_trace_dictionary_scope(self):
        config = _single_metric_config(
            {
                "id": "44444444-4444-4444-4444-444444444444",
                "name": "quality",
                "type": "annotation_metric",
                "label_id": "44444444-4444-4444-4444-444444444444",
                "output_type": "text",
                "aggregation": "count",
            }
        )

        sql, params, _ = DashboardQueryBuilder(config).build_all_queries()[0]

        assert (
            "ifNull(nullIf(a.tracer_project_id, toUUID('00000000-0000-0000-0000-000000000000')), "
            "dictGet('trace_dict', 'project_id', a.trace_id)) IN %(project_ids)s" in sql
        )
        assert "FROM traces AS trace_project_scan" not in sql
        assert params["annotation_organization_id"] == config["organization_id"]

    def test_user_breakdown_reads_bounded_direct_end_users_not_dictionary(self):
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            },
            breakdowns=[{"name": "user", "type": "system_metric"}],
        )

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert "end_users_dict" not in sql
        assert "FROM end_users AS eu FINAL" in compact_sql
        assert "WHERE eu.project_id IN %(project_ids)s" in compact_sql
        assert "AND eu.is_deleted = 0" in compact_sql
        assert params["project_ids"] == config["project_ids"]

    def test_user_breakdown_resolves_exact_and_remapped_ids_without_fanout(self):
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            },
            breakdowns=[{"name": "user_id_type", "type": "system_metric"}],
        )

        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        # The one request-scoped survivor map is reused for both span ids and
        # curated dimension rows; it never materializes a tenant-global window.
        assert compact_sql.count("end_user_id_remap FINAL") == 2
        assert "dashboard_candidate_end_user_ids AS" in compact_sql
        assert "FROM spans PREWHERE project_id IN %(project_ids)s" in compact_sql
        assert "OVER (PARTITION BY new_id)" not in compact_sql
        assert "AS eu_remap ON sp.end_user_id = eu_remap.any_id" in compact_sql
        assert (
            "AS eu_dimension_remap ON eu.end_user_id = eu_dimension_remap.any_id"
        ) in compact_sql
        assert "GROUP BY project_id, resolved_end_user_id" in compact_sql
        assert (
            "ON sp.project_id = eu_dimension.project_id AND "
            "if(eu_remap.survivor_id IS NULL OR "
            "eu_remap.survivor_id = toUUID(" in compact_sql
        )
        # Prefer an exact survivor row; fall back to the newest live member of
        # its many-to-one remap group.
        assert "tuple(eu.end_user_id = if(" in compact_sql
        assert "eu.version)) AS user_id" in compact_sql

    def test_user_dimension_tombstones_are_removed_after_latest_state(self):
        config = _single_metric_config(
            {
                "id": "user_count",
                "name": "user_count",
                "type": "system_metric",
                "aggregation": "count",
            }
        )

        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert "end_users_dict" not in sql
        # FINAL must be applied before the live-row predicate: filtering before
        # version collapse could resurrect an older label after a tombstone.
        assert (
            "FROM end_users AS eu FINAL LEFT JOIN" in compact_sql
            and "WHERE eu.project_id IN %(project_ids)s AND eu.is_deleted = 0"
            in compact_sql
        )
        assert "uniqExact(if(" in compact_sql
        assert "eu_dimension.user_id" in compact_sql

    def test_user_filter_uses_direct_dimension_and_keeps_external_id_semantics(self):
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "equal_to",
                "value": "customer@example.com",
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "end_users_dict" not in sql
        assert "FROM end_users AS eu FINAL" in sql
        assert "if(user_id = '', toString(end_user_id), user_id)" in sql
        assert params["f_0_val"] == "customer@example.com"
        assert params["direct_user_filter_0_val"] == "customer@example.com"
        compact_sql = " ".join(sql.split())
        assert "(sp.project_id, sp.end_user_id) IN (" in compact_sql
        assert "FROM end_users AS filtered_eu FINAL" in compact_sql
        assert "filtered_eu.project_id IN %(project_ids)s" in compact_sql
        assert "filtered_eu.is_deleted = 0" in compact_sql
        assert (
            "GROUP BY project_id, resolved_end_user_id HAVING "
            "if(curated_user_id = ''" in compact_sql
        )
        assert "matched_user.project_id AS project_id" in compact_sql
        assert "AS user_filter_physical_map" in compact_sql
        assert "filtered_dimension_candidate.project_id IN %(project_ids)s" in (
            compact_sql
        )
        assert "OVER (PARTITION BY new_id)" not in compact_sql
        assert "PREWHERE sp.project_id IN %(project_ids)s" in compact_sql
        assert "sp.start_time >= %(start_date)s" in compact_sql
        assert "sp.start_time < %(end_date)s" in compact_sql
        assert "WHERE sp.is_deleted = 0" in compact_sql
        assert "trace_session_id_remap" not in compact_sql

    def test_session_only_query_does_not_read_end_user_remap(self):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "session",
                "operator": "equal_to",
                "value": str(uuid.uuid4()),
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "trace_session_id_remap" in sql
        assert "end_user_id_remap" not in sql
        assert "AS session_filter_physical_map" in sql
        assert "old_id IN %(direct_session_filter_uuids)s" in sql
        assert "new_id IN %(direct_session_filter_uuids)s" in sql
        assert "OVER (PARTITION BY new_id)" not in sql
        assert "sp.trace_session_id IN (" in sql
        assert "PREWHERE sp.project_id IN %(project_ids)s" in sql
        assert len(params["direct_session_filter_uuids"]) == 1

    def test_combined_user_and_session_query_reads_both_remaps(self):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "equal_to",
                "value": "customer@example.com",
            },
            {
                "metric_type": "system_metric",
                "metric_name": "session",
                "operator": "equal_to",
                "value": str(uuid.uuid4()),
            },
        ]

        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "trace_session_id_remap" in sql
        assert "end_user_id_remap" in sql
        assert "session_filter_physical_map" in sql
        assert "user_filter_physical_map" in sql
        assert "OVER (PARTITION BY new_id)" not in sql

    def test_invalid_positive_session_filter_short_circuits_physical_scan(self):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "session",
                "operator": "equal_to",
                "value": "not-a-uuid",
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "AND (0)" in sql
        assert "direct_session_filter_uuids" not in params

    def test_large_session_candidate_set_keeps_exact_outer_plan(self):
        session_ids = [str(uuid.uuid4()) for _ in range(65)]
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "session",
                "operator": "contains",
                "value": session_ids,
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "session_filter_physical_map" not in sql
        assert "direct_session_filter_uuids" not in params
        assert params["f_0_val"] == session_ids

    def test_user_dimension_identity_is_project_scoped(self):
        config = _single_metric_config(
            {
                "id": "user_count",
                "name": "user_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["project_ids"] = [str(uuid.uuid4()), str(uuid.uuid4())]

        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert "eu.project_id AS project_id" in compact_sql
        assert "GROUP BY project_id, resolved_end_user_id" in compact_sql
        assert "ON sp.project_id = eu_dimension.project_id" in compact_sql

    def test_negative_user_filter_keeps_exact_enrichment_without_broad_prefilter(self):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "not_contains",
                "value": ["customer@example.com"],
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "user_filter_physical_map" not in sql
        assert "direct_user_filter_0_val" not in params
        assert params["f_0_val"] == ["customer@example.com"]

    def test_multiple_positive_user_filters_share_a_finite_physical_candidate_set(self):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "contains",
                "value": ["customer@example.com", "second@example.com"],
            },
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "equal_to",
                "value": "customer@example.com",
            },
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert compact_sql.count("AS user_filter_physical_map") == 1
        assert "curated_user_id) IN %(direct_user_filter_0_val)s" in compact_sql
        assert "curated_user_id) = %(direct_user_filter_1_val)s" in compact_sql
        assert params["direct_user_filter_0_val"] == [
            "customer@example.com",
            "second@example.com",
        ]
        assert params["direct_user_filter_1_val"] == "customer@example.com"

    def test_numeric_looking_user_ids_remain_string_typed(self):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "contains",
                "value": ["123", 456],
            },
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "equal_to",
                "value": "123",
            },
        ]

        _, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert params["direct_user_filter_0_val"] == ["123", "456"]
        assert params["direct_user_filter_1_val"] == "123"
        assert params["f_0_val"] == ["123", "456"]
        assert params["f_1_val"] == "123"

    def test_string_contains_preserves_zero_value(self):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "status",
                "operator": "str_contains",
                "value": 0,
            }
        ]

        _, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert params["f_0_val"] == "%0%"

    @pytest.mark.parametrize(
        "metric_name", ("trace_count", "span_count", "session_count", "user_count")
    )
    def test_identifier_count_filters_keep_numeric_value_as_string(self, metric_name):
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": metric_name,
                "operator": "equal_to",
                "value": "123",
            }
        ]

        _, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert params["f_0_val"] == "123"
        assert isinstance(params["f_0_val"], str)

    def test_uuid_user_filter_preserves_missing_dimension_fallback(self):
        fallback_user_id = str(uuid.uuid4())
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "contains",
                "value": [fallback_user_id],
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        compact_sql = " ".join(sql.split())

        assert "OR sp.end_user_id IN (" in compact_sql
        assert "AS fallback_user_physical_map" in compact_sql
        assert "WHERE survivor_id IN %(direct_user_fallback_uuids)s" in compact_sql
        assert "old_id IN %(direct_user_fallback_uuids)s" in compact_sql
        assert "OVER (PARTITION BY new_id)" not in compact_sql
        assert params["direct_user_fallback_uuids"] == (fallback_user_id,)
        assert params["direct_user_fallback_uuid_0"] == fallback_user_id

    def test_partial_user_filter_does_not_use_membership_prefilter(self):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "str_contains",
                "value": "customer",
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "user_filter_physical_map" not in sql
        assert "direct_user_filter_0_val" not in params

    def test_untyped_user_filter_does_not_become_inner_only(self):
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_name": "user",
                "operator": "equal_to",
                "value": "customer@example.com",
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "user_filter_physical_map" not in sql
        assert "direct_user_filter_0_val" not in params

    def test_large_uuid_user_set_disables_partial_prefilter(self):
        user_ids = [str(uuid.uuid4()) for _ in range(65)]
        config = _single_metric_config(
            {
                "id": "trace_count",
                "name": "trace_count",
                "type": "system_metric",
                "aggregation": "count_distinct",
            }
        )
        config["filters"] = [
            {
                "metric_type": "system_metric",
                "metric_name": "user",
                "operator": "contains",
                "value": user_ids,
            }
        ]

        sql, params, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "user_filter_physical_map" not in sql
        assert "direct_user_filter_0_val" not in params
        assert params["f_0_val"] == user_ids

    def test_eval_metric_keeps_legacy_columns(self):
        config = _single_metric_config(
            {
                "id": str(uuid.uuid4()),
                "name": "hallucination",
                "type": "eval_metric",
                "config_id": str(uuid.uuid4()),  # UUID → no DB lookup
                "output_type": "SCORE",
                "aggregation": "count",
            }
        )
        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        assert "usage_apicalllog" in sql
        assert "e._peerdb_is_deleted" in sql
        assert "e.is_deleted" not in sql
        assert "usage_main_scan._peerdb_version" in sql
        assert "usage_main_scan._version" not in sql
        assert "usage_main_latest._peerdb_is_deleted" in sql
        assert "usage_main_latest.is_deleted" not in sql

    def test_eval_metric_with_spans_breakdown_rewrites_spans_refs(self):
        config = _single_metric_config(
            {
                "id": str(uuid.uuid4()),
                "name": "hallucination",
                "type": "eval_metric",
                "config_id": str(uuid.uuid4()),
                "output_type": "SCORE",
                "aggregation": "count",
            },
            breakdowns=[{"name": "provider", "type": "system_metric"}],
        )
        sql, _, _ = DashboardQueryBuilderV2(config).build_all_queries()[0]
        # Spans JOIN present, its _peerdb_is_deleted rewritten to is_deleted
        assert "s.is_deleted" in sql or "is_deleted = 0" in sql
        assert "s._peerdb_is_deleted" not in sql
        # Legacy alias untouched
        assert "e._peerdb_is_deleted" in sql
        assert "e.is_deleted" not in sql


class TestInvalidMetricCombination:
    def test_cataloged_unknown_system_metric_fails_closed(self):
        config = _single_metric_config(
            {
                "id": "unknown_dimension",
                "name": "unknown_dimension",
                "property_id": "system_attribute:traces:unknown_dimension",
                "type": "system_metric",
                "aggregation": "count",
            }
        )

        with pytest.raises(
            InvalidMetricCombinationError,
            match="Unsupported cataloged system metric",
        ):
            DashboardQueryBuilder(config).build_all_queries()

    def test_cataloged_unknown_system_filter_fails_closed(self):
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
                "filters": [
                    {
                        "metric_type": "system_metric",
                        "metric_name": "unknown_dimension",
                        "property_id": "system_attribute:traces:unknown_dimension",
                        "operator": "equal_to",
                        "value": "value",
                    }
                ],
            }
        )

        with pytest.raises(
            InvalidMetricCombinationError,
            match="Unsupported cataloged system filter",
        ):
            DashboardQueryBuilder(config).build_all_queries()

    def test_cataloged_unknown_system_breakdown_fails_closed(self):
        config = _single_metric_config(
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            },
            breakdowns=[
                {
                    "name": "unknown_dimension",
                    "property_id": "system_attribute:traces:unknown_dimension",
                    "type": "system_metric",
                    "source": "traces",
                }
            ],
        )

        with pytest.raises(
            InvalidMetricCombinationError,
            match="Unsupported cataloged system breakdown",
        ):
            DashboardQueryBuilder(config).build_all_queries()

    @pytest.mark.parametrize(
        ("field", "value", "error_role"),
        [
            (
                "filters",
                [
                    {
                        "metric_type": "system_metric",
                        "metric_name": "unknown_dimension",
                        "property_id": "system_attribute:traces:unknown_dimension",
                        "operator": "equal_to",
                        "value": "value",
                    }
                ],
                "filter",
            ),
            (
                "breakdowns",
                [
                    {
                        "name": "unknown_dimension",
                        "property_id": "system_attribute:traces:unknown_dimension",
                        "type": "system_metric",
                        "source": "traces",
                    }
                ],
                "breakdown",
            ),
        ],
    )
    def test_eval_metric_rejects_unknown_cataloged_system_dimension(
        self,
        field,
        value,
        error_role,
    ):
        eval_id = "44444444-4444-4444-4444-444444444444"
        metric = {
            "id": eval_id,
            "name": "quality",
            "type": "eval_metric",
            "config_id": eval_id,
            "output_type": "SCORE",
            "aggregation": "count",
        }
        if field == "filters":
            metric["filters"] = value
            config = _single_metric_config(metric)
        else:
            config = _single_metric_config(metric, breakdowns=value)

        with pytest.raises(
            InvalidMetricCombinationError,
            match=f"Unsupported cataloged system {error_role}",
        ):
            DashboardQueryBuilder(config).build_all_queries()

    def test_avg_of_text_attribute_raises(self):
        config = _single_metric_config(
            {
                "id": "bot_wpm",
                "name": "bot_wpm",
                "type": "custom_attribute",
                "aggregation": "avg",
                "attribute_key": "bot_wpm",
                "attribute_type": "string",
            }
        )
        with pytest.raises(InvalidMetricCombinationError):
            DashboardQueryBuilder(config).build_all_queries()

    def test_count_of_text_attribute_is_allowed(self):
        config = _single_metric_config(
            {
                "id": "bot_wpm",
                "name": "bot_wpm",
                "type": "custom_attribute",
                "aggregation": "count_distinct",
                "attribute_key": "bot_wpm",
                "attribute_type": "string",
            }
        )
        sql, params, _ = DashboardQueryBuilder(config).build_all_queries()[0]
        assert "span_attr_str[%(custom_metric_attr_key)s]" in sql
        assert params["custom_metric_attr_key"] == "bot_wpm"

    @pytest.mark.parametrize("aggregation", ["min", "max"])
    def test_min_max_of_text_attribute_raise(self, aggregation):
        config = _single_metric_config(
            {
                "id": "final_status",
                "name": "final_status",
                "type": "custom_attribute",
                "aggregation": aggregation,
                "attribute_key": "final_status",
                "attribute_type": "string",
            }
        )

        with pytest.raises(InvalidMetricCombinationError):
            DashboardQueryBuilder(config).build_all_queries()

    def test_avg_of_numeric_attribute_is_allowed(self):
        config = _single_metric_config(
            {
                "id": "bot_wpm",
                "name": "bot_wpm",
                "type": "custom_attribute",
                "aggregation": "avg",
                "attribute_key": "bot_wpm",
                "attribute_type": "number",
            }
        )
        sql, params, _ = DashboardQueryBuilder(config).build_all_queries()[0]
        assert "avg(span_attr_num[%(custom_metric_attr_key)s])" in sql
        assert params["custom_metric_attr_key"] == "bot_wpm"

    def test_format_metric_result_surfaces_error(self):
        base = DashboardQueryBuilderBase(
            {"granularity": "day", "metrics": [], "breakdowns": []}
        )
        all_buckets = [datetime(2025, 1, 1).isoformat()]
        metric_info = {
            "id": "bot_wpm",
            "name": "bot_wpm",
            "aggregation": "avg",
            "error": "'avg' can't be applied to the text attribute 'bot_wpm'.",
        }
        result = base._format_metric_result(metric_info, [], all_buckets, {})
        assert result["error"].startswith("'avg' can't be applied")


class TestWidgetReorder:
    """POST /dashboard/<pk>/widgets/reorder/ — previously untested endpoint."""

    def _make_widget(self, dashboard, user, name, position):
        return DashboardWidget.objects.create(
            dashboard=dashboard,
            name=name,
            position=position,
            width=6,
            height=4,
            query_config={},
            chart_config={},
            created_by=user,
        )

    @pytest.mark.django_db
    def test_reorder_persists_new_positions(self, auth_client, dashboard, user):
        w0 = self._make_widget(dashboard, user, "A", 0)
        w1 = self._make_widget(dashboard, user, "B", 1)
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/reorder/",
            {"order": [str(w1.id), str(w0.id)]},
            format="json",
        )
        assert response.status_code == 200
        w0.refresh_from_db()
        w1.refresh_from_db()
        assert w1.position == 0
        assert w0.position == 1

    @pytest.mark.django_db
    def test_reorder_clamps_width_to_1_12(self, auth_client, dashboard, user):
        wide = self._make_widget(dashboard, user, "Wide", 0)
        narrow = self._make_widget(dashboard, user, "Narrow", 1)
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/reorder/",
            {
                "order": [
                    {"id": str(wide.id), "width": 99},
                    {"id": str(narrow.id), "width": 0},
                ]
            },
            format="json",
        )
        assert response.status_code == 200
        wide.refresh_from_db()
        narrow.refresh_from_db()
        assert wide.width == 12
        assert narrow.width == 1

    @pytest.mark.django_db
    def test_reorder_non_list_order_returns_400(self, auth_client, dashboard):
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/reorder/",
            {"order": "not-a-list"},
            format="json",
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_reorder_ignores_foreign_widget_ids(self, auth_client, dashboard, user):
        w0 = self._make_widget(dashboard, user, "A", 0)
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/reorder/",
            {"order": [str(uuid.uuid4()), str(w0.id)]},
            format="json",
        )
        assert response.status_code == 200
        w0.refresh_from_db()
        # foreign id occupies index 0 and is skipped; own widget takes index 1
        assert w0.position == 1


class TestWidgetDuplicate:
    """POST /dashboard/<pk>/widgets/<pk>/duplicate/ — previously untested endpoint."""

    @pytest.mark.django_db
    def test_duplicate_copies_config_name_and_position(
        self, auth_client, dashboard, dashboard_widget
    ):
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/duplicate/",
            {},
            format="json",
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["name"] == f"{dashboard_widget.name} (Copy)"
        assert data["position"] == dashboard_widget.position + 1
        assert data["width"] == dashboard_widget.width
        assert data["query_config"] == dashboard_widget.query_config
        assert (
            DashboardWidget.objects.filter(dashboard=dashboard, deleted=False).count()
            == 2
        )

    @pytest.mark.django_db
    def test_duplicate_copies_description_and_shifts_following_widgets(
        self, auth_client, dashboard, dashboard_widget, user
    ):
        dashboard_widget.name = "Widget A"
        dashboard_widget.description = "explains A"
        dashboard_widget.position = 0
        dashboard_widget.save(update_fields=["name", "description", "position"])
        widget_b = DashboardWidget.objects.create(
            dashboard=dashboard,
            name="Widget B",
            description="explains B",
            position=1,
            width=6,
            height=4,
            query_config={},
            chart_config={},
            created_by=user,
        )

        url = (
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/duplicate/"
        )
        response = auth_client.post(url, {}, format="json")
        assert response.status_code == 200, response.content
        copy = response.json()["result"]
        assert copy["name"] == "Widget A (Copy)"
        assert copy["description"] == "explains A"
        assert copy["position"] == 1

        widget_b.refresh_from_db()
        assert widget_b.position == 2
        ordered_names = list(
            DashboardWidget.objects.filter(
                dashboard=dashboard, deleted=False
            ).values_list("name", flat=True)
        )
        assert ordered_names == ["Widget A", "Widget A (Copy)", "Widget B"]

    @pytest.mark.django_db
    def test_duplicate_truncates_long_name_to_fit_suffix(
        self, auth_client, dashboard, dashboard_widget
    ):
        dashboard_widget.name = "a" * 255
        dashboard_widget.save(update_fields=["name"])

        url = (
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/duplicate/"
        )
        response = auth_client.post(url, {}, format="json")
        assert response.status_code == 200, response.content
        copy = response.json()["result"]
        assert len(copy["name"]) == 255
        assert copy["name"] == f"{'a' * (255 - len(' (Copy)'))} (Copy)"


class TestDashboardWorkspaceIsolation:
    """A dashboard in another workspace must be invisible (404) to this workspace."""

    def _other_ws_dashboard(self, organization, user):
        other_ws = Workspace.objects.create(
            name="Other workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        return Dashboard.objects.create(
            workspace=other_ws,
            name="Other WS Dashboard",
            created_by=user,
            updated_by=user,
        )

    @pytest.mark.django_db
    def test_retrieve_other_workspace_dashboard_is_blocked(
        self, auth_client, organization, user
    ):
        other = self._other_ws_dashboard(organization, user)
        response = auth_client.get(f"/tracer/dashboard/{other.id}/")
        assert response.status_code == 404
        assert "Other WS Dashboard" not in response.content.decode()

    @pytest.mark.django_db
    @pytest.mark.parametrize("method", ("put", "patch"))
    def test_update_other_workspace_dashboard_is_blocked(
        self, auth_client, organization, user, method
    ):
        other = self._other_ws_dashboard(organization, user)
        response = getattr(auth_client, method)(
            f"/tracer/dashboard/{other.id}/",
            {"name": "Hijacked"},
            format="json",
        )
        assert response.status_code == 404
        assert other.name not in response.content.decode()
        other.refresh_from_db()
        assert other.name == "Other WS Dashboard"

    @pytest.mark.django_db
    def test_delete_other_workspace_dashboard_is_blocked(
        self, auth_client, organization, user
    ):
        other = self._other_ws_dashboard(organization, user)
        response = auth_client.delete(f"/tracer/dashboard/{other.id}/")
        assert response.status_code == 404
        assert other.name not in response.content.decode()
        other.refresh_from_db()
        assert other.deleted is False

    @pytest.mark.django_db
    @pytest.mark.parametrize("method", ("get", "put", "patch", "delete"))
    def test_missing_dashboard_returns_not_found(self, auth_client, method):
        url = f"/tracer/dashboard/{uuid.uuid4()}/"
        request = getattr(auth_client, method)
        if method in ("put", "patch"):
            response = request(url, {"name": "Updated"}, format="json")
        else:
            response = request(url)
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"


class TestWidgetConfigPersistence:
    """A saved widget must keep its query_config."""

    @pytest.mark.django_db
    def test_widget_update_persists_query_config(
        self, auth_client, dashboard, dashboard_widget
    ):
        new_config = {
            "project_ids": [str(uuid.uuid4())],
            "granularity": "hour",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": "error_rate",
                    "name": "error_rate",
                    "type": "system_metric",
                    "aggregation": "avg",
                }
            ],
        }
        response = auth_client.put(
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/",
            {
                "name": dashboard_widget.name,
                "position": dashboard_widget.position,
                "width": dashboard_widget.width,
                "height": dashboard_widget.height,
                "query_config": new_config,
                "chart_config": dashboard_widget.chart_config,
            },
            format="json",
        )
        assert response.status_code == 200
        dashboard_widget.refresh_from_db()
        assert dashboard_widget.query_config["granularity"] == "hour"
        assert dashboard_widget.query_config["metrics"][0]["name"] == "error_rate"


class TestDashboardTimeRangeValidation:
    def test_custom_start_without_custom_end_rejected(self):
        from tracer.serializers.dashboard import DashboardTimeRangeSerializer

        serializer = DashboardTimeRangeSerializer(
            data={"custom_start": "2026-01-01T00:00:00Z"}
        )
        assert not serializer.is_valid()

    def test_neither_preset_nor_custom_rejected(self):
        from tracer.serializers.dashboard import DashboardTimeRangeSerializer

        serializer = DashboardTimeRangeSerializer(data={})
        assert not serializer.is_valid()


class TestMetricsCatalogPagination:
    def test_manual_catalog_actions_disable_drf_pagination(self):
        from tracer.views.dashboard import DashboardViewSet

        assert DashboardViewSet.metrics.kwargs["pagination_class"] is None
        assert DashboardViewSet.filter_values.kwargs["pagination_class"] is None

    def test_response_contract_covers_legacy_and_paginated_shapes(self):
        from tracer.serializers.dashboard import (
            DashboardMetricsCatalogResultSerializer,
        )

        legacy = DashboardMetricsCatalogResultSerializer(data={"metrics": []})
        assert legacy.is_valid(), legacy.errors

        paginated = DashboardMetricsCatalogResultSerializer(
            data={
                "metrics": [],
                "total": 401,
                "page": 2,
                "page_size": 200,
                "has_more": True,
            }
        )
        assert paginated.is_valid(), paginated.errors
        assert paginated.validated_data["total"] == 401
        assert paginated.validated_data["has_more"] is True

    @pytest.mark.django_db
    def test_pagination_returns_page_metadata(self, auth_client):
        response = auth_client.get("/tracer/dashboard/metrics/?page=1&page_size=5")
        assert response.status_code == 200
        result = response.json()["result"]
        assert result["page"] == 1
        assert result["page_size"] == 5
        assert "total" in result
        assert "has_more" in result
        assert len(result["metrics"]) <= 5

    @pytest.mark.django_db
    def test_later_page_preserves_exact_total_and_exhaustion(self, auth_client):
        catalog = [{"name": f"metric-{index}"} for index in range(5)]
        with patch(
            "tracer.views.dashboard.build_metrics_catalog_page",
            return_value=(catalog[4:], 5, False),
        ):
            response = auth_client.get("/tracer/dashboard/metrics/?page=3&page_size=2")

        assert response.status_code == 200
        result = response.json()["result"]
        assert result == {
            "metrics": [{"name": "metric-4"}],
            "total": 5,
            "page": 3,
            "page_size": 2,
            "has_more": False,
        }

    @pytest.mark.django_db
    def test_page_size_over_200_is_rejected(self, auth_client):
        response = auth_client.get("/tracer/dashboard/metrics/?page=1&page_size=999")
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_garbage_page_is_rejected(self, auth_client):
        response = auth_client.get("/tracer/dashboard/metrics/?page=abc&page_size=5")
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_unknown_query_parameter_is_rejected(self, auth_client):
        response = auth_client.get(
            "/tracer/dashboard/metrics/?page=1&page_size=5&surprise=true"
        )
        assert response.status_code == 400

    def test_query_serializer_enforces_positive_bounded_pages(self):
        from tracer.serializers.dashboard import (
            DashboardMetricsCatalogQuerySerializer,
        )

        assert not DashboardMetricsCatalogQuerySerializer(
            data={"page": 0, "page_size": 50}
        ).is_valid()
        assert not DashboardMetricsCatalogQuerySerializer(
            data={"page": 1, "page_size": 201}
        ).is_valid()
        valid = DashboardMetricsCatalogQuerySerializer(
            data={"page": 1, "page_size": 200}
        )
        assert valid.is_valid(), valid.errors
        unknown = DashboardMetricsCatalogQuerySerializer(data={"surprise": True})
        assert not unknown.is_valid()
        assert "surprise" in unknown.errors
        invalid_project = DashboardMetricsCatalogQuerySerializer(
            data={"project_ids": "not-a-uuid"}
        )
        assert not invalid_project.is_valid()
        assert "project_ids" in invalid_project.errors

    def test_page_family_walk_counts_all_but_reads_only_boundary_slices(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.dashboard_metrics_catalog import (
            _CatalogPageFamily,
            _paginate_catalog_families,
        )

        count_calls = []
        read_calls = []

        def family(name, rows):
            return _CatalogPageFamily(
                name=name,
                count_rows=lambda: count_calls.append(name) or len(rows),
                read_rows=lambda offset, limit: (
                    read_calls.append((name, offset, limit))
                    or rows[offset : offset + limit]
                ),
            )

        rows, total, has_more = _paginate_catalog_families(
            [
                family("system_metrics", [{"name": "s0"}, {"name": "s1"}]),
                family(
                    "eval_metrics",
                    [
                        {"name": "e0"},
                        {"name": "e1"},
                        {"name": "e2"},
                        {"name": "e3"},
                    ],
                ),
                family(
                    "annotation_metrics",
                    [{"name": "a0"}, {"name": "a1"}],
                ),
            ],
            page=2,
            page_size=4,
            deadline=ReadDeadline.start(8_500),
        )

        assert count_calls == [
            "system_metrics",
            "eval_metrics",
            "annotation_metrics",
        ]
        assert read_calls == [
            ("eval_metrics", 2, 2),
            ("annotation_metrics", 0, 2),
        ]
        assert [row["name"] for row in rows] == ["e2", "e3", "a0", "a1"]
        assert total == 8
        assert has_more is False

    def test_page_first_order_does_not_change_with_python_casefold_page_size(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.dashboard_metrics_catalog import build_metrics_catalog_page

        workspace = SimpleNamespace(id="workspace-order", organization=object())
        preordered = [
            {
                "name": "z",
                "display_name": "ss",
                "category": "system_metric",
                "source": "traces",
                "type": "string",
            },
            {
                "name": "a",
                "display_name": "ß",
                "category": "system_metric",
                "source": "traces",
                "type": "string",
            },
        ]

        def read_page(page, page_size):
            with (
                patch(
                    "tracer.services.dashboard_metrics_catalog._resolve_metrics_catalog_project_scope",
                    return_value=([], False),
                ),
                patch(
                    "tracer.services.dashboard_metrics_catalog.build_metrics_catalog",
                    return_value=[dict(row) for row in preordered],
                ),
                patch(
                    "tracer.services.dashboard_metrics_catalog._run_metrics_catalog_pg_snapshot",
                    side_effect=lambda _deadline, read: read(),
                ),
            ):
                rows, _total, _has_more = build_metrics_catalog_page(
                    workspace,
                    page=page,
                    page_size=page_size,
                    include_custom_attributes=False,
                    category="system_metric",
                    deadline=ReadDeadline.start(8_500),
                )
            return [row["display_name"] for row in rows]

        assert read_page(1, 2) == read_page(1, 1) + read_page(2, 1)
        assert read_page(1, 2) == ["ss", "ß"]

    def test_required_family_count_failure_reads_no_payload(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.dashboard_metrics_catalog import (
            MetricsCatalogUnavailable,
            _CatalogPageFamily,
            _paginate_catalog_families,
        )

        read_rows = MagicMock(return_value=[])
        families = [
            _CatalogPageFamily("system_metrics", lambda: 3, read_rows),
            _CatalogPageFamily(
                "annotation_metrics",
                lambda: (_ for _ in ()).throw(RuntimeError("private db error")),
                read_rows,
            ),
        ]

        with pytest.raises(MetricsCatalogUnavailable) as exc_info:
            _paginate_catalog_families(
                families,
                page=1,
                page_size=2,
                deadline=ReadDeadline.start(8_500),
            )

        assert exc_info.value.family == "annotation_metrics"
        read_rows.assert_not_called()

    def test_queryset_family_applies_slice_before_materializing(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.dashboard_metrics_catalog import (
            _queryset_catalog_family,
        )

        class FakeQuerySet:
            def __init__(self):
                self.values_fields = None
                self.slices = []

            def values(self, *fields):
                self.values_fields = fields
                return self

            def count(self):
                return 10_000

            def __getitem__(self, value):
                self.slices.append(value)
                return [{"id": index} for index in range(value.start, value.stop)]

        queryset = FakeQuerySet()
        deadline = ReadDeadline.start(8_500)
        with patch(
            "tracer.services.dashboard_metrics_catalog._run_metrics_catalog_pg_read",
            side_effect=lambda _deadline, _family, read: read(),
        ):
            family = _queryset_catalog_family(
                name="eval_metrics",
                queryset=queryset,
                fields=("id", "name"),
                convert=lambda row: {"name": str(row["id"])},
                deadline=deadline,
            )
            assert family.count_rows() == 10_000
            assert family.read_rows(4_000, 50)[0] == {"name": "4000"}

        assert queryset.values_fields == ("id", "name")
        assert queryset.slices == [slice(4_000, 4_050)]

    @pytest.mark.parametrize(
        (
            "family_category",
            "family_source",
            "family_sources",
            "category",
            "source",
            "expected",
        ),
        [
            ("eval_metric", "all", ("all",), "eval_metric", "all", True),
            ("eval_metric", "all", ("all",), "eval_metric", "traces", False),
            (
                "annotation_metric",
                "both",
                ("datasets", "traces"),
                "annotation_metric",
                "datasets",
                True,
            ),
            (
                "annotation_metric",
                "both",
                ("datasets", "traces"),
                "annotation_metric",
                "simulation",
                False,
            ),
            ("custom_column", "datasets", (), "", "datasets", True),
            ("custom_column", "datasets", (), "eval_metric", "datasets", False),
        ],
    )
    def test_category_and_source_are_applied_before_family_reads(
        self,
        family_category,
        family_source,
        family_sources,
        category,
        source,
        expected,
    ):
        from tracer.services.dashboard_metrics_catalog import (
            _catalog_family_requested,
        )

        assert (
            _catalog_family_requested(
                category=category,
                source=source,
                family_category=family_category,
                family_source=family_source,
                family_sources=family_sources,
            )
            is expected
        )

    def test_project_eval_search_query_is_correlated_and_page_ordered(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.dashboard_metrics_catalog import (
            _CatalogPageFamily,
            build_metrics_catalog_page,
        )

        captured_querysets = []

        def capture_family(*, name, queryset, **_kwargs):
            captured_querysets.append(queryset)
            return _CatalogPageFamily(name, lambda: 0, lambda _offset, _limit: [])

        project_id = "11111111-1111-4111-8111-111111111111"
        workspace = SimpleNamespace(
            id="22222222-2222-4222-8222-222222222222",
            organization="33333333-3333-4333-8333-333333333333",
        )
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog._resolve_metrics_catalog_project_scope",
                return_value=([project_id], True),
            ),
            patch(
                "tracer.services.dashboard_metrics_catalog._queryset_catalog_family",
                side_effect=capture_family,
            ),
            patch(
                "tracer.services.dashboard_metrics_catalog._run_metrics_catalog_pg_snapshot",
                side_effect=lambda _deadline, read: read(),
            ),
        ):
            metrics, total, has_more = build_metrics_catalog_page(
                workspace,
                page=1,
                page_size=50,
                project_ids_param=project_id,
                include_custom_attributes=False,
                search="quality",
                category="eval_metric",
                source="all",
                deadline=ReadDeadline.start(8_500),
            )

        assert metrics == []
        assert total == 0
        assert has_more is False
        assert len(captured_querysets) == 1
        sql = str(captured_querysets[0].query).upper()
        assert "EXISTS" in sql
        assert "LOWER" in sql
        assert "QUALITY" in sql

    def test_bounded_view_routes_page_first_and_never_builds_legacy_catalog(self):
        from tracer.views.dashboard import DashboardViewSet

        request = SimpleNamespace(
            workspace=SimpleNamespace(id="workspace-page-first"),
            query_params={"page": "2", "page_size": "25", "search": "quality"},
            validated_query_data={
                "project_ids": [],
                "category": "",
                "source": "",
                "search": "quality",
                "page": 2,
                "page_size": 25,
                "per_eval_config": False,
                "exclude_custom_attributes": True,
            },
        )
        with (
            patch(
                "tracer.views.dashboard.build_metrics_catalog_page",
                return_value=([{"name": "quality"}], 26, False),
            ) as page_builder,
            patch(
                "tracer.views.dashboard.get_cached_metrics_catalog"
            ) as legacy_builder,
        ):
            response = inspect.unwrap(DashboardViewSet.metrics)(
                DashboardViewSet(), request
            )

        assert response.status_code == 200
        assert response.data["result"] == {
            "metrics": [{"name": "quality"}],
            "total": 26,
            "page": 2,
            "page_size": 25,
            "has_more": False,
        }
        page_builder.assert_called_once()
        assert page_builder.call_args.kwargs["search"] == "quality"
        assert page_builder.call_args.kwargs["include_custom_attributes"] is False
        legacy_builder.assert_not_called()

    def test_unpaged_compatibility_shape_is_deadline_bound_and_deprecated(self):
        from tracer.views.dashboard import DashboardViewSet

        request = SimpleNamespace(
            workspace=SimpleNamespace(id="workspace-legacy"),
            query_params={},
            validated_query_data={
                "project_ids": [],
                "category": "",
                "source": "",
                "search": "",
                "per_eval_config": False,
                "exclude_custom_attributes": True,
            },
        )
        with (
            patch("tracer.views.dashboard.build_metrics_catalog_page") as page_builder,
            patch(
                "tracer.views.dashboard.get_cached_metrics_catalog",
                return_value=[{"name": "legacy"}],
            ) as legacy_builder,
        ):
            response = inspect.unwrap(DashboardViewSet.metrics)(
                DashboardViewSet(), request
            )

        assert response.status_code == 200
        assert response.data["result"] == {"metrics": [{"name": "legacy"}]}
        assert response["Deprecation"] == "true"
        assert legacy_builder.call_args.kwargs["deadline"] is not None
        page_builder.assert_not_called()

    def test_requested_family_failure_is_sanitized_503(self):
        from tracer.services.dashboard_metrics_catalog import (
            MetricsCatalogUnavailable,
        )
        from tracer.views.dashboard import DashboardViewSet

        with patch(
            "tracer.views.dashboard.build_metrics_catalog_page",
            side_effect=MetricsCatalogUnavailable("annotation_metrics"),
        ):
            request = SimpleNamespace(
                workspace=SimpleNamespace(id="workspace-1"),
                query_params={
                    "category": "annotation_metric",
                    "page": "1",
                    "page_size": "50",
                },
                validated_query_data={
                    "project_ids": [],
                    "category": "annotation_metric",
                    "source": "",
                    "search": "",
                    "page": 1,
                    "page_size": 50,
                    "per_eval_config": False,
                    "exclude_custom_attributes": False,
                },
            )
            response = inspect.unwrap(DashboardViewSet.metrics)(
                DashboardViewSet(), request
            )

        assert response.status_code == 503
        payload = response.data
        assert payload["code"] == "service_unavailable"
        assert "annotation_metrics" not in str(payload)

    def test_incomplete_catalog_is_never_cached(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.dashboard_metrics_catalog import (
            METRICS_CATALOG_TIMEOUT_MS,
            MetricsCatalogUnavailable,
            get_cached_metrics_catalog,
        )

        workspace = SimpleNamespace(id="workspace-complete-only")
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.cache.get",
                return_value=None,
            ),
            patch("tracer.services.dashboard_metrics_catalog.cache.set") as cache_set,
            patch(
                "tracer.services.dashboard_metrics_catalog.build_metrics_catalog",
                side_effect=MetricsCatalogUnavailable("custom_columns"),
            ),
        ):
            with pytest.raises(MetricsCatalogUnavailable):
                get_cached_metrics_catalog(
                    workspace,
                    include_custom_attributes=False,
                    deadline=ReadDeadline.start(METRICS_CATALOG_TIMEOUT_MS),
                )

        cache_set.assert_not_called()

    def test_catalog_pg_families_are_uncapped_and_restore_inherited_setting(self):
        from tracer.services import dashboard_metrics_catalog as catalog
        from tracer.tests.test_postgres_application_read_policy import FakePostgres

        pg = FakePostgres(outer=True)
        deadline = MagicMock()
        deadline.remaining_ms.return_value = 8_000
        with (
            patch.object(catalog, "connection", pg),
            patch.object(catalog.transaction, "atomic", pg.atomic),
        ):
            for name in ("first_family", "second_family"):
                assert (
                    catalog._run_metrics_catalog_pg_read(
                        deadline, name, lambda name=name: pg.execute(f"SELECT {name}")
                    )
                    == f"SELECT {name}"
                )
                assert pg.timeout == "750ms" and pg.in_atomic_block
        assert pg.query_timeouts == ["0", "0"]
        assert not pg.wrappers

    def test_catalog_counts_and_slices_share_a_read_only_repeatable_snapshot(self):
        from tracer.services import dashboard_metrics_catalog as catalog
        from tracer.tests.test_postgres_application_read_policy import FakePostgres

        deadline = MagicMock()
        deadline.remaining_ms.return_value = 8_000
        pg = FakePostgres()

        def read_page():
            # Count/slice scopes nest before the snapshot's first actual SQL.
            catalog._run_metrics_catalog_pg_read(
                deadline, "count", lambda: pg.execute("SELECT count")
            )
            return catalog._run_metrics_catalog_pg_read(
                deadline, "slice", lambda: pg.execute("SELECT page")
            )

        with (
            patch.object(catalog, "connection", pg),
            patch.object(catalog.transaction, "atomic", pg.atomic),
        ):
            result = catalog._run_metrics_catalog_pg_snapshot(deadline, read_page)

        assert result == "SELECT page"
        assert [sql for sql, _ in pg.events if sql.startswith("SET TRANSACTION")] == [
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
        ]
        assert pg.query_timeouts == ["0", "0"]
        assert pg.timeout == "750ms" and not pg.in_atomic_block and not pg.wrappers

    def test_stalled_remote_cache_is_skipped_without_spending_request_wall(self):
        import time

        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.dashboard_metrics_catalog import (
            get_cached_metrics_catalog,
        )

        remote_cache = MagicMock()
        remote_cache.get.side_effect = lambda *_args, **_kwargs: time.sleep(5)
        remote_cache.set.side_effect = lambda *_args, **_kwargs: time.sleep(5)
        metrics = [{"name": "complete"}]

        started = time.monotonic()
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.caches",
                {"default": remote_cache},
            ),
            patch(
                "tracer.services.dashboard_metrics_catalog.cache",
                remote_cache,
            ),
            patch(
                "tracer.services.dashboard_metrics_catalog.build_metrics_catalog",
                return_value=metrics,
            ),
        ):
            result = get_cached_metrics_catalog(
                SimpleNamespace(id="workspace-remote-cache"),
                deadline=ReadDeadline.start(100),
            )
        elapsed = time.monotonic() - started

        assert result == metrics
        assert elapsed < 0.5
        remote_cache.get.assert_not_called()
        remote_cache.set.assert_not_called()

    def test_static_scope_is_deterministic_and_skips_dynamic_readers(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.dashboard_metrics_catalog import (
            METRICS_CATALOG_TIMEOUT_MS,
            _metric_catalog_sort_key,
            build_metrics_catalog,
        )

        workspace = SimpleNamespace(
            id="workspace-static",
            organization=object(),
            organization_id="organization-static",
        )
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.Project.objects.filter"
            ) as project_filter,
            patch(
                "tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService"
            ) as analytics,
            patch(
                "tracer.services.dashboard_metrics_catalog.AnnotationLabelScoresProjectPG"
            ) as annotation_source,
        ):
            metrics = build_metrics_catalog(
                workspace,
                include_custom_attributes=False,
                category="system_metric",
                source="datasets",
                deadline=ReadDeadline.start(METRICS_CATALOG_TIMEOUT_MS),
            )

        assert metrics
        assert all(item["category"] == "system_metric" for item in metrics)
        assert all(item["source"] == "datasets" for item in metrics)
        assert metrics == sorted(metrics, key=_metric_catalog_sort_key)
        project_filter.assert_not_called()
        analytics.assert_not_called()
        annotation_source.assert_not_called()

    def test_attribute_future_uses_shared_deadline_and_fails_closed(self):
        from tracer.services.clickhouse.read_budget import ReadDeadline
        from tracer.services.dashboard_metrics_catalog import (
            METRICS_CATALOG_TIMEOUT_MS,
            MetricsCatalogUnavailable,
            build_metrics_catalog,
        )

        project_id = "11111111-1111-4111-8111-111111111111"
        analytics = MagicMock()
        analytics.get_span_attribute_keys_ch_for_projects.side_effect = RuntimeError(
            "private attribute failure"
        )
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog._run_metrics_catalog_pg_read",
                return_value=[project_id],
            ),
            patch(
                "tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService",
                return_value=analytics,
            ),
        ):
            with pytest.raises(MetricsCatalogUnavailable) as exc_info:
                build_metrics_catalog(
                    SimpleNamespace(
                        id="workspace-worker",
                        organization=object(),
                        organization_id="organization-worker",
                    ),
                    project_ids_param=project_id,
                    category="custom_attribute",
                    source="traces",
                    deadline=ReadDeadline.start(METRICS_CATALOG_TIMEOUT_MS),
                )

        assert exc_info.value.family == "custom_attributes"
        kwargs = analytics.get_span_attribute_keys_ch_for_projects.call_args.kwargs
        assert 0 < kwargs["timeout_ms"] <= METRICS_CATALOG_TIMEOUT_MS

    @pytest.mark.django_db
    def test_scope_skips_unrequested_dynamic_families(
        self,
        auth_client,
    ):
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.cache.get",
                return_value=None,
            ),
            patch("tracer.services.dashboard_metrics_catalog.cache.set"),
            patch(
                "tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService"
            ) as analytics,
            patch(
                "tracer.services.dashboard_metrics_catalog.AnnotationLabelScoresProjectPG"
            ) as annotation_source,
        ):
            response = auth_client.get(
                "/tracer/dashboard/metrics/"
                "?category=system_metric&source=datasets&page=1&page_size=50"
            )

        assert response.status_code == 200
        metrics = response.json()["result"]["metrics"]
        assert metrics
        assert all(item["category"] == "system_metric" for item in metrics)
        assert all(item["source"] == "datasets" for item in metrics)
        analytics.assert_not_called()
        annotation_source.assert_not_called()

    @pytest.mark.django_db
    def test_custom_attribute_worker_failure_is_503_and_uses_shared_timeout(
        self,
        auth_client,
        observe_project,
    ):
        analytics = MagicMock()
        analytics.get_span_attribute_keys_ch_for_projects.side_effect = RuntimeError(
            "private attribute failure"
        )
        with (
            patch(
                "tracer.services.dashboard_metrics_catalog.cache.get",
                return_value=None,
            ),
            patch("tracer.services.dashboard_metrics_catalog.cache.set") as cache_set,
            patch(
                "tracer.services.dashboard_metrics_catalog.V2AnalyticsQueryService",
                return_value=analytics,
            ),
        ):
            response = auth_client.get(
                "/tracer/dashboard/metrics/",
                {
                    "project_ids": str(observe_project.id),
                    "category": "custom_attribute",
                    "page": 1,
                    "page_size": 50,
                },
            )

        assert response.status_code == 503
        assert "private attribute failure" not in str(response.json())
        cache_set.assert_not_called()
        kwargs = analytics.get_span_attribute_keys_ch_for_projects.call_args.kwargs
        assert 0 < kwargs["timeout_ms"] <= settings.INTERACTIVE_READ_DEFAULT_WALL_MS


class TestDashboardAuthRequired:
    @pytest.mark.django_db
    def test_unauthenticated_list_is_blocked(self, api_client):
        response = api_client.get("/tracer/dashboard/")
        assert response.status_code == 401

    @pytest.mark.django_db
    def test_unauthenticated_metrics_is_blocked(self, api_client):
        response = api_client.get("/tracer/dashboard/metrics/")
        assert response.status_code == 401


class TestAnnotationMetricAggregation:
    def _annotation_sql(self, output_type, aggregation="avg"):
        config = {
            "project_ids": ["proj1"],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": "a1",
                    "name": "quality",
                    "type": "annotation_metric",
                    "label_id": str(uuid.uuid4()),
                    "aggregation": aggregation,
                    "output_type": output_type,
                }
            ],
        }
        sql, _, _ = DashboardQueryBuilder(config).build_all_queries()[0]
        return sql

    def test_thumbs_up_down_uses_up_percentage(self):
        from tracer.services.clickhouse.query_builders.filters import (
            thumbs_vote_sql_expr,
        )

        sql = self._annotation_sql("thumbs_up_down")
        expected_expr = thumbs_vote_sql_expr("a.value")
        assert expected_expr in sql
        assert f"countIf({expected_expr} = 'up') * 100.0 /" in sql
        assert f"greatest(countIf({expected_expr} IS NOT NULL), 1)" in sql

    def test_categorical_uses_count(self):
        sql = self._annotation_sql("categorical")
        assert "count() AS value" in sql

    def test_text_uses_count(self):
        sql = self._annotation_sql("text", "count")
        assert "count() AS value" in sql


class TestDashboardQueryValidation:
    def test_implicit_all_scope_is_concrete_and_changes_with_workspace_membership(
        self,
    ):
        workspace = MagicMock()
        workspace.id = uuid.uuid4()
        first_project_id = uuid.uuid4()
        second_project_id = uuid.uuid4()
        first_dataset_id = uuid.uuid4()
        second_dataset_id = uuid.uuid4()

        def scoped_queryset(ids):
            queryset = MagicMock()
            queryset.values_list.return_value = ids
            return queryset

        trace_metric = {
            "id": "latency",
            "name": "latency",
            "type": "system_metric",
            "source": "traces",
            "aggregation": "avg",
        }
        dataset_metric = {
            "id": "row_count",
            "name": "row_count",
            "type": "system_metric",
            "source": "datasets",
            "aggregation": "count",
        }
        query_config = {
            "project_ids": [],
            "dataset_ids": [],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [trace_metric, dataset_metric],
        }

        with (
            patch(
                "tracer.views.dashboard.project_queryset_for_stored_workspace",
                side_effect=[
                    scoped_queryset([first_project_id, second_project_id]),
                    scoped_queryset([first_project_id]),
                ],
            ),
            patch(
                "model_hub.utils.workspace_scope.scoped_dataset_queryset_for_stored_workspace",
                side_effect=[
                    scoped_queryset([first_dataset_id, second_dataset_id]),
                    scoped_queryset([first_dataset_id]),
                ],
            ),
        ):
            first_scope = _materialize_dashboard_query_scope(
                query_config,
                workspace,
                trace_metrics=[trace_metric],
                dataset_metrics=[dataset_metric],
            )
            current_scope = _materialize_dashboard_query_scope(
                query_config,
                workspace,
                trace_metrics=[trace_metric],
                dataset_metrics=[dataset_metric],
            )

        first_key = snapshot_cache_key(
            "dashboard-query",
            {
                "workspace_id": str(workspace.id),
                "query_config": first_scope,
            },
        )
        current_key = snapshot_cache_key(
            "dashboard-query",
            {
                "workspace_id": str(workspace.id),
                "query_config": current_scope,
            },
        )
        assert first_scope["project_ids"] == sorted(
            [str(first_project_id), str(second_project_id)]
        )
        assert first_scope["dataset_ids"] == sorted(
            [str(first_dataset_id), str(second_dataset_id)]
        )
        assert current_scope["project_ids"] == [str(first_project_id)]
        assert current_scope["dataset_ids"] == [str(first_dataset_id)]
        assert current_key != first_key

    @pytest.mark.django_db
    def test_default_workspace_scope_includes_legacy_null_resources(
        self, organization, workspace, user, project
    ):
        legacy_project = Project.no_workspace_objects.create(
            name="Legacy null project",
            organization=organization,
            workspace=None,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        legacy_dataset = Dataset.no_workspace_objects.create(
            name="Legacy null dataset",
            organization=organization,
            workspace=None,
            user=user,
        )
        Project.no_workspace_objects.filter(id=legacy_project.id).update(workspace=None)
        Dataset.no_workspace_objects.filter(id=legacy_dataset.id).update(workspace=None)
        legacy_project.refresh_from_db()
        legacy_dataset.refresh_from_db()
        assert legacy_project.workspace_id is None
        assert legacy_dataset.workspace_id is None
        other_workspace = Workspace.objects.create(
            name="Other workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        excluded_project = Project.no_workspace_objects.create(
            name="Other workspace project",
            organization=organization,
            workspace=other_workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        excluded_dataset = Dataset.no_workspace_objects.create(
            name="Other workspace dataset",
            organization=organization,
            workspace=other_workspace,
            user=user,
        )
        query_config = {
            "project_ids": [],
            "dataset_ids": [],
            "granularity": "day",
            "time_range": {"preset": "7D"},
            "metrics": [],
        }

        scoped = _materialize_dashboard_query_scope(
            query_config,
            workspace,
            trace_metrics=[{"source": "traces"}],
            dataset_metrics=[{"source": "datasets"}],
        )

        assert str(project.id) in scoped["project_ids"]
        assert str(legacy_project.id) in scoped["project_ids"]
        assert str(excluded_project.id) not in scoped["project_ids"]
        assert str(legacy_dataset.id) in scoped["dataset_ids"]
        assert str(excluded_dataset.id) not in scoped["dataset_ids"]

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AnalyticsQueryService")
    def test_cross_workspace_project_ids_returns_400(
        self, mock_analytics_cls, auth_client, organization, user
    ):
        other_ws = Workspace.objects.create(
            name="Other workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        other_project = Project.objects.create(
            name="Other workspace project",
            organization=organization,
            workspace=other_ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        response = auth_client.post(
            "/tracer/dashboard/query/",
            {
                "project_ids": [str(other_project.id)],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == 400
        mock_analytics_cls.return_value.execute_ch_query.assert_not_called()

    @pytest.mark.django_db
    def test_materialize_scope_drops_soft_deleted_project(
        self, organization, workspace
    ):
        from tracer.services.project_deletion import soft_delete_projects
        from tracer.views.dashboard import _materialize_dashboard_query_scope

        live = Project.objects.create(
            name="Live Observe",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        deleted = Project.objects.create(
            name="Deleted Observe",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        soft_delete_projects(
            Project.no_workspace_objects.filter(id=deleted.id), "observe"
        )

        scoped = _materialize_dashboard_query_scope(
            {
                "project_ids": [str(live.id), str(deleted.id)],
                "metrics": [{"id": "latency", "type": "system_metric"}],
            },
            workspace=workspace,
            trace_metrics=[{"source": "traces"}],
            dataset_metrics=[],
        )
        assert scoped["project_ids"] == [str(live.id)]

    @pytest.mark.django_db
    def test_materialize_scope_all_requested_deleted_is_empty(
        self, organization, workspace
    ):
        from tracer.services.project_deletion import soft_delete_projects
        from tracer.views.dashboard import _materialize_dashboard_query_scope

        Project.objects.create(
            name="Unrequested Live Observe",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        deleted = Project.objects.create(
            name="Only Deleted Observe",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        soft_delete_projects(
            Project.no_workspace_objects.filter(id=deleted.id), "observe"
        )

        scoped = _materialize_dashboard_query_scope(
            {
                "project_ids": [str(deleted.id)],
                "metrics": [{"id": "latency", "type": "system_metric"}],
            },
            workspace=workspace,
            trace_metrics=[{"source": "traces"}],
            dataset_metrics=[],
        )
        assert scoped["project_ids"] == []

    @pytest.mark.django_db
    def test_materialize_scope_rejects_deleted_project_from_other_workspace(
        self, organization, workspace, user
    ):
        from tracer.services.project_deletion import soft_delete_projects
        from tracer.views.dashboard import (
            DashboardQueryScopeError,
            _materialize_dashboard_query_scope,
        )

        live = Project.objects.create(
            name="Live Here",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        other_ws = Workspace.objects.create(
            name="Other Deleted WS",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        other_deleted = Project.objects.create(
            name="Deleted Elsewhere",
            organization=organization,
            workspace=other_ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        soft_delete_projects(
            Project.no_workspace_objects.filter(id=other_deleted.id), "observe"
        )

        with pytest.raises(DashboardQueryScopeError):
            _materialize_dashboard_query_scope(
                {
                    "project_ids": [str(live.id), str(other_deleted.id)],
                    "metrics": [{"id": "latency", "type": "system_metric"}],
                },
                workspace=workspace,
                trace_metrics=[{"source": "traces"}],
                dataset_metrics=[],
            )

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_query_with_soft_deleted_project_returns_200_for_live_projects(
        self, mock_analytics_cls, auth_client, organization, workspace
    ):
        from tracer.services.project_deletion import soft_delete_projects

        live = Project.objects.create(
            name="Live API Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        deleted = Project.objects.create(
            name="Deleted API Project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        soft_delete_projects(
            Project.no_workspace_objects.filter(id=deleted.id), "observe"
        )
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = []
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service

        response = auth_client.post(
            "/tracer/dashboard/query/",
            {
                "project_ids": [str(live.id), str(deleted.id)],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                        "source": "traces",
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == 200

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AnalyticsQueryService")
    def test_invalid_dataset_ids_returns_400(self, mock_analytics_cls, auth_client):
        response = auth_client.post(
            "/tracer/dashboard/query/",
            {
                "dataset_ids": [str(uuid.uuid4())],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "row_count",
                        "name": "row_count",
                        "type": "system_metric",
                        "source": "datasets",
                        "aggregation": "count",
                    }
                ],
            },
            format="json",
        )
        assert response.status_code == 400


class TestDashboardUpdateValidation:
    @pytest.mark.django_db
    def test_patch_empty_name_rejected(self, auth_client, dashboard):
        response = auth_client.patch(
            f"/tracer/dashboard/{dashboard.id}/",
            {"name": ""},
            format="json",
        )
        assert response.status_code == 400
        dashboard.refresh_from_db()
        assert dashboard.name == "Test Dashboard"

    @pytest.mark.django_db
    def test_patch_whitespace_name_rejected(self, auth_client, dashboard):
        response = auth_client.patch(
            f"/tracer/dashboard/{dashboard.id}/",
            {"name": "   "},
            format="json",
        )
        assert response.status_code == 400
        dashboard.refresh_from_db()
        assert dashboard.name == "Test Dashboard"


class TestFilterValuesEndpoint:
    URL = "/tracer/dashboard/filter_values/"

    @pytest.mark.django_db
    def test_missing_metric_name_returns_400(self, auth_client):
        response = auth_client.get(
            self.URL, {"source": "traces", "metric_type": "system_metric"}
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_blank_metric_name_returns_400(self, auth_client):
        response = auth_client.get(self.URL, {"metric_name": "", "source": "traces"})
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_invalid_source_returns_400(self, auth_client):
        response = auth_client.get(
            self.URL, {"metric_name": "model", "source": "bogus"}
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_invalid_metric_type_returns_400(self, auth_client):
        response = auth_client.get(
            self.URL, {"metric_name": "model", "metric_type": "bogus"}
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_non_uuid_dataset_id_returns_400(self, auth_client):
        response = auth_client.get(
            self.URL,
            {
                "metric_name": "col",
                "source": "dataset_column",
                "dataset_id": "not-a-uuid",
            },
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=False)
    def test_system_metric_returns_empty_when_clickhouse_disabled(
        self, _mock_ch, auth_client
    ):
        response = auth_client.get(
            self.URL, {"metric_name": "model", "metric_type": "system_metric"}
        )
        assert response.status_code == 200
        assert response.json()["result"]["values"] == []

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_traces_system_metric_returns_distinct_values(
        self, mock_analytics_cls, _mock_ch, auth_client, project
    ):
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = [{"val": "gpt-4"}, {"val": "claude-3"}]
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service

        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "system_metric",
                "metric_name": "model",
                "project_ids": str(project.id),
            },
        )
        assert response.status_code == 200
        body = response.content.decode()
        assert "gpt-4" in body
        assert "claude-3" in body

    @pytest.mark.django_db
    def test_dataset_column_non_uuid_column_returns_400(self, auth_client):
        response = auth_client.get(
            self.URL,
            {
                "source": "dataset_column",
                "metric_name": "not-a-uuid",
                "dataset_id": str(uuid.uuid4()),
            },
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    def test_dataset_column_unknown_column_returns_empty(self, auth_client):
        # A column/dataset not owned by this workspace resolves to no values.
        response = auth_client.get(
            self.URL,
            {
                "source": "dataset_column",
                "metric_name": str(uuid.uuid4()),
                "dataset_id": str(uuid.uuid4()),
            },
        )
        assert response.status_code == 200
        assert response.json()["result"]["values"] == []

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.V2AnalyticsQueryService")
    def test_traces_enduser_metric_returns_values(
        self, mock_analytics_cls, _mock_ch, auth_client, project
    ):
        mock_service = MagicMock()
        mock_result = MagicMock()
        mock_result.data = [{"val": "external"}, {"val": "internal"}]
        mock_service.execute_ch_query.return_value = mock_result
        mock_analytics_cls.return_value = mock_service

        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "system_metric",
                "metric_name": "user_id_type",
                "project_ids": str(project.id),
            },
        )
        assert response.status_code == 200
        body = response.content.decode()
        assert "external" in body
        assert "internal" in body

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=False)
    def test_simulation_source_fails_closed_when_clickhouse_disabled(
        self, _mock_ch, auth_client
    ):
        response = auth_client.get(
            self.URL,
            {
                "source": "simulation",
                "metric_type": "system_metric",
                "metric_name": "status",
            },
        )
        assert response.status_code == 503
        payload = response.json()
        assert payload["code"] == "service_unavailable"
        assert "temporarily unavailable" in json.dumps(payload)

    @pytest.mark.django_db
    def test_dataset_column_flattens_array_cells(
        self, auth_client, organization, workspace
    ):
        from model_hub.models.choices import (
            DataTypeChoices,
            SourceChoices,
            StatusType,
        )
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

        dataset = Dataset.objects.create(
            name="DS", organization=organization, workspace=workspace
        )
        column = Column.objects.create(
            id=uuid.uuid4(),
            name="lang",
            data_type=DataTypeChoices.ARRAY.value,
            source=SourceChoices.OTHERS.value,
            status=StatusType.RUNNING.value,
            dataset=dataset,
        )
        for order, value in enumerate(
            ['["English","French"]', '["English","Spanish"]']
        ):
            row = Row.objects.create(dataset=dataset, order=order)
            Cell.objects.create(dataset=dataset, column=column, row=row, value=value)

        response = auth_client.get(
            self.URL,
            {
                "source": "dataset_column",
                "metric_name": str(column.id),
                "dataset_id": str(dataset.id),
            },
        )
        assert response.status_code == 200
        labels = {v["value"] for v in response.json()["result"]["values"]}
        # array cells flattened to individual elements, deduped
        assert labels == {"English", "French", "Spanish"}
        assert '["English","French"]' not in labels


class TestFilterValuesAnnotationBranches:
    URL = "/tracer/dashboard/filter_values/"

    def _label(self, organization, workspace, ltype, settings=None):
        from model_hub.models.develop_annotations import AnnotationsLabels

        return AnnotationsLabels.objects.create(
            name=f"L-{ltype}",
            type=ltype,
            organization=organization,
            workspace=workspace,
            settings=settings or {},
        )

    @pytest.mark.django_db
    def test_star_label_returns_star_options(
        self, auth_client, organization, workspace
    ):
        label = self._label(organization, workspace, "star", {"no_of_stars": 3})
        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "annotation_metric",
                "metric_name": str(label.id),
            },
        )
        assert response.status_code == 200
        values = response.json()["result"]["values"]
        assert [v["value"] for v in values] == ["1", "2", "3"]
        assert values[0]["label"] == "1 star"
        assert values[2]["label"] == "3 stars"

    @pytest.mark.django_db
    def test_thumbs_label_returns_up_down_options(
        self, auth_client, organization, workspace
    ):
        label = self._label(organization, workspace, "thumbs_up_down")
        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "annotation_metric",
                "metric_name": str(label.id),
            },
        )
        assert response.status_code == 200
        values = response.json()["result"]["values"]
        assert {v["value"] for v in values} == {"thumbs_up", "thumbs_down"}

    @pytest.mark.django_db
    def test_workspace_label_without_requested_project_score_returns_empty(
        self,
        auth_client,
        project,
        organization,
        workspace,
    ):
        label = self._label(organization, workspace, "thumbs_up_down")
        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "annotation_metric",
                "metric_name": str(label.id),
                "project_ids": str(project.id),
                "page_size": 20,
            },
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == []

    @pytest.mark.django_db
    def test_workspace_label_with_requested_project_score_returns_values(
        self,
        auth_client,
        project,
        organization,
        workspace,
    ):
        from model_hub.models.score import Score

        label = self._label(organization, workspace, "thumbs_up_down")
        Score.no_workspace_objects.bulk_create(
            [
                Score(
                    source_type="trace",
                    trace_id=uuid.uuid4(),
                    tracer_project_id=project.id,
                    label=label,
                    value={"value": "up"},
                    organization=organization,
                    workspace=workspace,
                )
            ]
        )
        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "annotation_metric",
                "metric_name": str(label.id),
                "project_ids": str(project.id),
                "page_size": 20,
            },
        )

        assert response.status_code == 200
        assert {item["value"] for item in response.json()["result"]["values"]} == {
            "thumbs_up",
            "thumbs_down",
        }

    @pytest.mark.django_db
    def test_unknown_label_returns_empty(self, auth_client):
        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "annotation_metric",
                "metric_name": str(uuid.uuid4()),
            },
        )
        assert response.status_code == 200
        assert response.json()["result"]["values"] == []

    @pytest.mark.django_db
    def test_label_from_unrequested_project_does_not_expose_settings(
        self,
        auth_client,
        project,
        organization,
        workspace,
    ):
        from model_hub.models.develop_annotations import AnnotationsLabels

        other_project = Project.objects.create(
            name="Other project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        foreign_label = AnnotationsLabels.no_workspace_objects.create(
            name="Other project choices",
            type="categorical",
            organization=organization,
            workspace=workspace,
            project=other_project,
            settings={
                "options": [
                    {"label": "must-not-leak"},
                    {"label": "also-private"},
                ],
                "strategy": None,
                "auto_annotate": False,
                "multi_choice": False,
                "rule_prompt": "",
            },
        )

        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "annotation_metric",
                "metric_name": str(foreign_label.id),
                "project_ids": str(project.id),
            },
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == []

    @pytest.mark.django_db
    def test_label_from_another_workspace_does_not_expose_settings(
        self,
        auth_client,
        project,
        user,
    ):
        from accounts.models.organization import Organization
        from model_hub.models.develop_annotations import AnnotationsLabels

        other_organization = Organization.objects.create(name="Other organization")
        other_workspace = Workspace.objects.create(
            name="Other workspace",
            organization=other_organization,
            created_by=user,
        )
        foreign_label = AnnotationsLabels.no_workspace_objects.create(
            name="Foreign choices",
            type="categorical",
            organization=other_organization,
            workspace=other_workspace,
            settings={
                "options": [
                    {"label": "tenant-secret"},
                    {"label": "also-secret"},
                ],
                "strategy": None,
                "auto_annotate": False,
                "multi_choice": False,
                "rule_prompt": "",
            },
        )

        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "annotation_metric",
                "metric_name": str(foreign_label.id),
                "project_ids": str(project.id),
            },
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == []


class TestFilterValuesEvalBranches:
    URL = "/tracer/dashboard/filter_values/"

    @staticmethod
    def _eval_config(project, organization, workspace, *, output, choices=None):
        from model_hub.models.evals_metric import EvalTemplate
        from tracer.models.custom_eval_config import CustomEvalConfig

        template = EvalTemplate.no_workspace_objects.create(
            name=f"{output} eval",
            organization=organization,
            workspace=workspace,
            config={"output": output},
            choices=choices or [],
        )
        config = CustomEvalConfig.no_workspace_objects.create(
            name=f"{output} config",
            project=project,
            eval_template=template,
        )
        return config, template

    @pytest.mark.django_db
    def test_config_and_template_ids_resolve_choice_values(
        self,
        auth_client,
        project,
        organization,
        workspace,
    ):
        config, template = self._eval_config(
            project,
            organization,
            workspace,
            output="choices",
            choices=["Accepted", "Rejected"],
        )

        for metric_name in (str(config.id), str(template.id)):
            response = auth_client.get(
                self.URL,
                {
                    "source": "traces",
                    "metric_type": "eval_metric",
                    "metric_name": metric_name,
                    "project_ids": str(project.id),
                },
            )

            assert response.status_code == 200
            assert response.json()["result"]["values"] == [
                {"value": "Accepted", "label": "Accepted"},
                {"value": "Rejected", "label": "Rejected"},
            ]

    @pytest.mark.django_db
    def test_pass_fail_config_returns_canonical_values(
        self,
        auth_client,
        project,
        organization,
        workspace,
    ):
        config, _template = self._eval_config(
            project,
            organization,
            workspace,
            output="Pass/Fail",
        )

        response = auth_client.get(
            self.URL,
            {
                "source": "traces",
                "metric_type": "eval_metric",
                "metric_name": str(config.id),
                "project_ids": str(project.id),
            },
        )

        assert response.status_code == 200
        assert response.json()["result"]["values"] == [
            {"value": "Passed", "label": "Passed"},
            {"value": "Failed", "label": "Failed"},
        ]

    @pytest.mark.django_db
    def test_eval_from_unrequested_project_does_not_expose_choices(
        self,
        auth_client,
        project,
        organization,
        workspace,
    ):
        other_project = Project.objects.create(
            name="Other eval project",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        config, template = self._eval_config(
            other_project,
            organization,
            workspace,
            output="choices",
            choices=["must-not-leak"],
        )

        for metric_name in (str(config.id), str(template.id)):
            response = auth_client.get(
                self.URL,
                {
                    "source": "traces",
                    "metric_type": "eval_metric",
                    "metric_name": metric_name,
                    "project_ids": str(project.id),
                },
            )

            assert response.status_code == 200
            assert response.json()["result"]["values"] == []


class TestSimulationAgents:
    URL = "/tracer/dashboard/simulation-agents/"

    def _agent(self, organization, workspace, name="Agent A", deleted=False):
        from simulate.models.agent_definition import AgentDefinition

        agent = AgentDefinition.objects.create(
            agent_name=name,
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            inbound=True,
            description="test agent",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        if deleted:
            agent.deleted = True
            agent.save(update_fields=["deleted"])
        return agent

    @pytest.mark.django_db
    def test_returns_workspace_agents_without_obs_link(
        self, auth_client, organization, workspace
    ):
        agent = self._agent(organization, workspace, "Voice Agent")
        response = auth_client.get(self.URL)
        assert response.status_code == 200
        agents = response.json()["result"]["agents"]
        found = next((a for a in agents if a["id"] == str(agent.id)), None)
        assert found is not None
        assert found["name"] == "Voice Agent"
        assert found["observability_project_id"] is None

    @pytest.mark.django_db
    def test_excludes_deleted_agents(self, auth_client, organization, workspace):
        agent = self._agent(organization, workspace, "Deleted Agent", deleted=True)
        response = auth_client.get(self.URL)
        assert response.status_code == 200
        ids = {a["id"] for a in response.json()["result"]["agents"]}
        assert str(agent.id) not in ids

    @pytest.mark.django_db
    def test_excludes_other_workspace_agents(
        self, auth_client, organization, user, workspace
    ):
        other_ws = Workspace.objects.create(
            name="Other workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        agent = self._agent(organization, other_ws, "Other WS Agent")
        response = auth_client.get(self.URL)
        assert response.status_code == 200
        ids = {a["id"] for a in response.json()["result"]["agents"]}
        assert str(agent.id) not in ids


class TestWidgetExecutePreviewBranches:
    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    def test_execute_query_widget_without_metrics_returns_400(
        self, _mock_ch, auth_client, dashboard, user
    ):
        widget = DashboardWidget.objects.create(
            dashboard=dashboard,
            name="No metrics",
            position=0,
            width=6,
            height=4,
            query_config={"granularity": "day", "metrics": []},
            chart_config={},
            created_by=user,
        )
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/{widget.id}/query/"
        )
        assert response.status_code == 400

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=False)
    def test_preview_returns_400_when_clickhouse_disabled(
        self, _mock_ch, auth_client, dashboard, sample_query_config
    ):
        response = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/preview/",
            {"query_config": sample_query_config},
            format="json",
        )
        assert response.status_code == 400


class TestWidgetWriteIsolation:
    """Foreign-workspace widget *writes* must be rejected with no mutation.
    (Read isolation is covered by TestWidgetReadEndpoints; this covers writes:
    create / update / destroy / reorder / duplicate.)"""

    def _foreign(self, organization, user):
        other_ws = Workspace.objects.create(
            name="Other WS",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        dash = Dashboard.objects.create(
            workspace=other_ws,
            name="Foreign Dashboard",
            created_by=user,
            updated_by=user,
        )
        widget = DashboardWidget.objects.create(
            dashboard=dash,
            name="Foreign Widget",
            position=0,
            width=6,
            height=4,
            query_config={},
            chart_config={},
            created_by=user,
        )
        return dash, widget

    @pytest.mark.django_db
    def test_create_under_foreign_dashboard_blocked(
        self, auth_client, organization, user
    ):
        dash, _ = self._foreign(organization, user)
        before = DashboardWidget.objects.filter(dashboard=dash).count()
        resp = auth_client.post(
            f"/tracer/dashboard/{dash.id}/widgets/",
            {
                "name": "Injected",
                "position": 0,
                "width": 6,
                "height": 4,
                "query_config": {},
                "chart_config": {},
            },
            format="json",
        )
        assert resp.status_code == 404
        assert DashboardWidget.objects.filter(dashboard=dash).count() == before

    @pytest.mark.django_db
    def test_update_foreign_widget_blocked(self, auth_client, organization, user):
        dash, widget = self._foreign(organization, user)
        resp = auth_client.put(
            f"/tracer/dashboard/{dash.id}/widgets/{widget.id}/",
            {
                "name": "Hijacked",
                "position": 0,
                "width": 6,
                "height": 4,
                "query_config": {},
                "chart_config": {},
            },
            format="json",
        )
        assert resp.status_code == 404
        widget.refresh_from_db()
        assert widget.name == "Foreign Widget"

    @pytest.mark.django_db
    def test_destroy_foreign_widget_blocked(self, auth_client, organization, user):
        dash, widget = self._foreign(organization, user)
        resp = auth_client.delete(f"/tracer/dashboard/{dash.id}/widgets/{widget.id}/")
        assert resp.status_code == 404
        widget.refresh_from_db()
        assert widget.deleted is False

    @pytest.mark.django_db
    def test_reorder_foreign_dashboard_blocked(self, auth_client, organization, user):
        dash, widget = self._foreign(organization, user)
        resp = auth_client.post(
            f"/tracer/dashboard/{dash.id}/widgets/reorder/",
            {"order": [str(widget.id)]},
            format="json",
        )
        assert resp.status_code == 404
        widget.refresh_from_db()
        assert widget.position == 0

    @pytest.mark.django_db
    def test_duplicate_foreign_widget_blocked(self, auth_client, organization, user):
        dash, widget = self._foreign(organization, user)
        before = DashboardWidget.objects.filter(dashboard=dash).count()
        resp = auth_client.post(
            f"/tracer/dashboard/{dash.id}/widgets/{widget.id}/duplicate/"
        )
        assert resp.status_code == 404
        assert widget.name not in resp.content.decode()
        assert DashboardWidget.objects.filter(dashboard=dash).count() == before


class TestQueryEngineFailure:
    """A ClickHouse error mid-execution must degrade gracefully (no 500 crash)
    on every query-executing endpoint."""

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.DashboardWidgetViewSet._execute_ch_query_config")
    def test_query_action_survives_ch_failure(
        self, mock_execute_query, auth_client, observe_project
    ):
        mock_execute_query.side_effect = Exception("CH exploded")
        resp = auth_client.post(
            "/tracer/dashboard/query/",
            {
                "project_ids": [str(observe_project.id)],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
            },
            format="json",
        )
        # Direct dashboard reads fail closed with a sanitized client error,
        # never a 500 or an indefinitely pending response.
        assert resp.status_code == 400

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.get_clickhouse_client")
    def test_execute_query_survives_ch_failure(
        self, mock_get_client, _mock_enabled, auth_client, dashboard, dashboard_widget
    ):
        client = MagicMock()
        client.execute_read.side_effect = Exception("CH exploded")
        mock_get_client.return_value = client
        resp = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/{dashboard_widget.id}/query/"
        )
        assert resp.status_code == 400

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True)
    @patch("tracer.views.dashboard.get_clickhouse_client")
    def test_preview_survives_ch_failure(
        self,
        mock_get_client,
        _mock_enabled,
        auth_client,
        dashboard,
        sample_query_config,
    ):
        client = MagicMock()
        client.execute_read.side_effect = Exception("CH exploded")
        mock_get_client.return_value = client
        resp = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/preview/",
            {"query_config": sample_query_config},
            format="json",
        )
        assert resp.status_code == 400


class TestWidgetMutationErrorBranches:
    """Nonexistent-target error branches for the mutation actions."""

    @pytest.mark.django_db
    def test_destroy_nonexistent_widget_returns_404(self, auth_client, dashboard):
        resp = auth_client.delete(
            f"/tracer/dashboard/{dashboard.id}/widgets/{uuid.uuid4()}/"
        )
        assert resp.status_code == 404

    @pytest.mark.django_db
    def test_duplicate_nonexistent_widget_rejected(self, auth_client, dashboard):
        before = DashboardWidget.objects.filter(dashboard=dashboard).count()
        resp = auth_client.post(
            f"/tracer/dashboard/{dashboard.id}/widgets/{uuid.uuid4()}/duplicate/"
        )
        assert resp.status_code == 404
        assert DashboardWidget.objects.filter(dashboard=dashboard).count() == before


class TestQueryMalformedInput:
    @pytest.mark.django_db
    def test_malformed_project_uuid_returns_400(self, auth_client):
        resp = auth_client.post(
            "/tracer/dashboard/query/",
            {
                "project_ids": ["not-a-uuid"],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
            },
            format="json",
        )
        assert resp.status_code == 400


class TestXSSPayloadNonExecutable:
    """A markup/XSS metric name is currently echoed back in the response body
    (pre-existing; the parameterize-the-attribute-key follow-up removes the
    reflection). Until then, assert the reflection is inert: the response is
    served as application/json, so a reflected <script> is JSON text, never
    rendered HTML."""

    @pytest.mark.django_db
    @patch("tracer.views.dashboard.AnalyticsQueryService")
    def test_xss_metric_name_response_is_json_not_html(
        self, mock_analytics_cls, auth_client, observe_project
    ):
        service = MagicMock()
        result = MagicMock()
        result.data = []
        service.execute_ch_query.return_value = result
        mock_analytics_cls.return_value = service
        payload = '<script>alert("xss")</script>'
        resp = auth_client.post(
            "/tracer/dashboard/query/",
            {
                "project_ids": [str(observe_project.id)],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": payload,
                        "name": payload,
                        "type": "system_metric",
                        "aggregation": "avg",
                    }
                ],
            },
            format="json",
        )
        # The key no longer reaches SQL text, so it is no longer rejected.
        # On dev the 400 came from `_sanitize_attr_key`, an SQL-IDENTIFIER gate
        # that existed only because the key was interpolated:
        # `s.span_attr_str['{attr_key}']`. This branch binds it instead --
        # `{attr_map}[%(custom_metric_attr_key)s]` -- so an unknown metric name
        # is now ordinary data and the request succeeds with no rows.
        assert resp.status_code == 200
        # The property this test actually guards is unchanged and is asserted
        # directly: a reflected payload is inert because the response is JSON
        # and the browser is forbidden from sniffing it as HTML.
        assert resp["Content-Type"].startswith("application/json")
        assert resp["X-Content-Type-Options"] == "nosniff"
        assert not resp.content.lstrip().startswith(b"<")
        # The payload IS reflected verbatim inside a JSON string value -- Django
        # does not escape "<" and does not need to. Inertness comes from the two
        # headers above, not from mangling the value, so assert the payload is
        # carried as JSON data rather than asserting it is absent.
        import json as _json

        echoed = _json.loads(resp.content)["result"]["metrics"][0]
        assert echoed["id"] == payload and echoed["name"] == payload


@pytest.mark.django_db
@pytest.mark.parametrize("metric_type", ["system_metric", "eval_metric"])
def test_dashboard_refresh_schedules_exact_snapshot_without_inline_rollup(
    auth_client,
    observe_project,
    metric_type,
):
    name = "latency" if metric_type == "system_metric" else str(uuid.uuid4())

    def _snapshot(_kind, _identity, *, refresh, pending_payload, **_kwargs):
        return pending_payload if refresh else None

    with (
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            side_effect=_snapshot,
        ) as scheduler,
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            side_effect=AssertionError("refresh must schedule an exact snapshot"),
        ),
        patch(
            "tracer.views.dashboard.AnalyticsQueryService",
            side_effect=AssertionError("public poll must not use legacy ClickHouse"),
        ),
    ):
        response = auth_client.post(
            "/tracer/dashboard/query/?refresh=true",
            {
                "project_ids": [str(observe_project.id)],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": name,
                        "name": name,
                        "type": metric_type,
                        "aggregation": "avg",
                    }
                ],
            },
            format="json",
        )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["query_status"] == "pending"
    assert result["query_complete"] is False
    assert result["query_refreshing"] is True
    assert result["query_sampled"] is False
    assert result["metrics"] == []
    assert scheduler.call_count == 2
    probe, refresh = scheduler.call_args_list
    assert probe.args == refresh.args
    assert probe.kwargs["refresh"] is False
    assert probe.kwargs["schedule_on_miss"] is False
    assert refresh.kwargs["refresh"] is True
    assert refresh.kwargs.get("schedule_on_miss", True) is True
    assert result == refresh.kwargs["pending_payload"]
    if metric_type == "eval_metric":
        assert refresh.args[1]["eval_snapshot_semantics"] == "latest-per-bucket-v2"
    else:
        assert "eval_snapshot_semantics" not in refresh.args[1]


@pytest.mark.django_db
def test_dashboard_query_replays_legacy_metric_filter_without_400(
    auth_client,
    observe_project,
):
    analytics = MagicMock()
    analytics.execute_ch_query.return_value = SimpleNamespace(
        data=[{"time_bucket": datetime(2026, 8, 1, tzinfo=UTC), "value": 12.0}],
        columns=["time_bucket", "value"],
    )

    with (
        patch(
            "tracer.views.dashboard.DashboardQueryBuilderV2",
            wraps=DashboardQueryBuilderV2,
        ) as builder,
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            return_value=analytics,
        ),
        patch(
            "tracer.views.dashboard._read_dashboard_rollup_fast_path",
            side_effect=AssertionError("trace filters require an exact snapshot"),
        ),
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            return_value=None,
        ) as scheduler,
    ):
        response = auth_client.post(
            "/tracer/dashboard/query/",
            {
                "project_ids": [str(observe_project.id)],
                "granularity": "day",
                "time_range": {"preset": "7D"},
                "metrics": [
                    {
                        "id": "latency",
                        "name": "latency",
                        "type": "system_metric",
                        "aggregation": "avg",
                        "source": "traces",
                        "filters": [
                            {
                                "metric_name": "status",
                                "metric_type": "system_metric",
                                "operator": "equal_to",
                                "source": "traces",
                                "value": "OK",
                            }
                        ],
                    }
                ],
            },
            format="json",
        )

    assert response.status_code == 200
    scheduler.assert_called_once()
    assert scheduler.call_args.kwargs["refresh"] is False
    assert scheduler.call_args.kwargs["schedule_on_miss"] is False
    result = response.json()["result"]
    assert result["query_complete"] is True
    assert result["query_exact"] is True
    assert result["query_sampled"] is False
    assert result["query_provenance"] == "exact_snapshot"
    analytics.execute_ch_query.assert_called_once()
    query_config = builder.call_args_list[0].args[0]
    assert query_config["require_versioned_snapshot"] is True
    normalized_filter = query_config["metrics"][0]["filters"][0]
    assert {
        key: value
        for key, value in normalized_filter.items()
        if key != "canonical_filter"
    } == {
        "metric_name": "status",
        "metric_type": "system_metric",
        "operator": "equal_to",
        "source": "traces",
        "value": "OK",
    }
    assert normalized_filter["canonical_filter"] == {
        "column_id": "status",
        "source": "traces",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "OK",
            "col_type": "SYSTEM_METRIC",
        },
    }


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["execute", "preview"])
def test_widget_refresh_schedules_exact_snapshot_without_inline_rollup(
    action,
    auth_client,
    dashboard,
    dashboard_widget,
    observe_project,
):
    query_config = {
        "project_ids": [str(observe_project.id)],
        "granularity": "day",
        "time_range": {"preset": "7D"},
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
    }
    dashboard_widget.query_config = query_config
    dashboard_widget.save(update_fields=["query_config"])

    def _snapshot(_kind, _identity, *, refresh, pending_payload, **_kwargs):
        return pending_payload if refresh else None

    with (
        patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True),
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            side_effect=_snapshot,
        ) as scheduler,
        patch(
            "tracer.views.dashboard.V2AnalyticsQueryService",
            side_effect=AssertionError("refresh must schedule an exact snapshot"),
        ),
        patch(
            "tracer.views.dashboard.get_clickhouse_client",
            side_effect=AssertionError("public poll must not use legacy ClickHouse"),
        ),
    ):
        if action == "execute":
            response = auth_client.post(
                f"/tracer/dashboard/{dashboard.id}/widgets/"
                f"{dashboard_widget.id}/query/?refresh=true"
            )
        else:
            response = auth_client.post(
                f"/tracer/dashboard/{dashboard.id}/widgets/preview/?refresh=true",
                {"query_config": query_config},
                format="json",
            )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["query_status"] == "pending"
    assert result["query_complete"] is False
    assert result["query_refreshing"] is True
    assert result["query_sampled"] is False
    assert result["metrics"] == []
    assert scheduler.call_count == 2
    probe, refresh = scheduler.call_args_list
    assert probe.args == refresh.args
    assert probe.kwargs["refresh"] is False
    assert probe.kwargs["schedule_on_miss"] is False
    assert refresh.kwargs["refresh"] is True
    assert refresh.kwargs.get("schedule_on_miss", True) is True
    assert result == refresh.kwargs["pending_payload"]


# ===========================================================================
# Dashboard resolve-workspace
# ===========================================================================


@pytest.fixture
def second_workspace(db, user, organization):
    """A second (non-default) workspace the test user belongs to."""
    ws = Workspace.objects.create(
        name="Second Workspace",
        display_name="Second WS",
        description="A second workspace for testing",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    from accounts.models.workspace import WorkspaceMembership

    org_membership = None
    try:
        from accounts.models.organization_membership import (
            OrganizationMembership,
        )

        org_membership = OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization
        ).first()
    except Exception:
        pass

    WorkspaceMembership.no_workspace_objects.create(
        workspace=ws,
        user=user,
        role="workspace_admin",
        invited_by=user,
        organization_membership=org_membership,
    )
    return ws


@pytest.fixture
def dashboard_in_second_ws(db, second_workspace, user):
    """A dashboard that lives in the second workspace."""
    return Dashboard.objects.create(
        workspace=second_workspace,
        name="Dashboard in Second WS",
        description="Belongs to the second workspace",
        created_by=user,
        updated_by=user,
    )


@pytest.fixture
def member_user_for_dashboard(db, organization, workspace):
    """A regular member user (non-owner/admin) for access-control tests."""
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership

    member = User.objects.create_user(
        email="dashboard-member@futureagi.com",
        password="testpassword123",
        name="Dashboard Member",
        organization=organization,
        organization_role="member",
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=member,
        role="workspace_member",
    )
    return member


@pytest.fixture
def member_auth_client(api_client, member_user_for_dashboard, workspace):
    """Authenticated API client for a regular member user."""
    api_client.force_authenticate(user=member_user_for_dashboard)
    api_client.set_workspace(workspace)
    yield api_client
    api_client.stop_workspace_injection()


@pytest.mark.django_db
class TestDashboardResolveWorkspace:
    """Tests for GET /tracer/dashboard/{id}/resolve-workspace/."""

    def test_resolve_returns_workspace_for_dashboard_in_current_ws(
        self, auth_client, dashboard
    ):
        response = auth_client.get(
            f"/tracer/dashboard/{dashboard.id}/resolve-workspace/"
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["workspace_id"] == str(dashboard.workspace_id)
        assert data["workspace_name"] == (
            dashboard.workspace.display_name or dashboard.workspace.name
        )

    def test_resolve_returns_correct_ws_for_dashboard_in_other_ws(
        self, auth_client, dashboard_in_second_ws, second_workspace
    ):
        response = auth_client.get(
            f"/tracer/dashboard/{dashboard_in_second_ws.id}/resolve-workspace/"
        )
        assert response.status_code == 200
        data = response.json()["result"]
        assert data["workspace_id"] == str(second_workspace.id)

    def test_resolve_returns_404_for_unknown_dashboard(self, auth_client):
        import uuid as _uuid

        fake_id = str(_uuid.uuid4())
        response = auth_client.get(f"/tracer/dashboard/{fake_id}/resolve-workspace/")
        assert response.status_code == 404

    def test_resolve_returns_404_for_deleted_dashboard(self, auth_client, dashboard):
        dashboard.deleted = True
        dashboard.save()
        response = auth_client.get(
            f"/tracer/dashboard/{dashboard.id}/resolve-workspace/"
        )
        assert response.status_code == 404

    def test_resolve_returns_404_when_user_has_no_access(
        self,
        member_auth_client,
        dashboard_in_second_ws,
    ):
        """A regular member in the default workspace should not be able to
        resolve a dashboard in a second workspace they haven't joined."""
        response = member_auth_client.get(
            f"/tracer/dashboard/{dashboard_in_second_ws.id}/resolve-workspace/"
        )
        assert response.status_code == 404

    def test_resolve_returns_404_for_dashboard_in_different_org(
        self, auth_client, dashboard_in_second_ws
    ):
        """A dashboard in a different organization must always return 404."""
        from accounts.models.organization import Organization

        other_org = Organization.objects.create(
            name="Other Org",
            display_name="Other Organization",
        )
        dashboard_in_second_ws.workspace.organization = other_org
        dashboard_in_second_ws.workspace.save()

        response = auth_client.get(
            f"/tracer/dashboard/{dashboard_in_second_ws.id}/resolve-workspace/"
        )
        assert response.status_code == 404

    def test_resolve_returns_404_for_inactive_workspace(
        self, auth_client, dashboard_in_second_ws, second_workspace
    ):
        """A dashboard whose workspace was deactivated must not resolve: the
        user would be switched into a workspace they cannot use."""
        second_workspace.is_active = False
        second_workspace.save(update_fields=["is_active"])

        response = auth_client.get(
            f"/tracer/dashboard/{dashboard_in_second_ws.id}/resolve-workspace/"
        )
        assert response.status_code == 404

    def test_retrieve_returns_404_for_dashboard_in_other_workspace(
        self, auth_client, dashboard_in_second_ws
    ):
        """The detail fetch must answer 404, not 400, when the dashboard lives
        in another workspace: the frontend's recovery keys off 404."""
        response = auth_client.get(f"/tracer/dashboard/{dashboard_in_second_ws.id}/")
        assert response.status_code == 404

    def test_retrieve_returns_404_for_unknown_dashboard(self, auth_client):
        import uuid as _uuid

        response = auth_client.get(f"/tracer/dashboard/{_uuid.uuid4()}/")
        assert response.status_code == 404

    def test_resolve_returns_404_for_request_marked_without_workspace_access(
        self, auth_client, dashboard_in_second_ws, monkeypatch
    ):
        """A request authentication marked as having no workspace seat reads
        no workspace rows, so it must not learn which workspace owns one."""
        import tracer.views.dashboard as dashboard_views

        monkeypatch.setattr(
            dashboard_views, "has_no_workspace_access", lambda request: True
        )
        response = auth_client.get(
            f"/tracer/dashboard/{dashboard_in_second_ws.id}/resolve-workspace/"
        )
        assert response.status_code == 404
        assert "workspace_id" not in response.content.decode()


_NUMERIC_PRESENCE_COLUMNS = [
    ("latency", "latency_ms"),
    ("error_rate", "CASE WHEN status='ERROR' THEN 1.0 ELSE 0.0 END"),
    ("tokens", "total_tokens"),
    ("total_tokens", "total_tokens"),
    ("input_tokens", "prompt_tokens"),
    ("prompt_tokens", "prompt_tokens"),
    ("output_tokens", "completion_tokens"),
    ("completion_tokens", "completion_tokens"),
    ("cost", "cost"),
]
# TTFT_FILTER_EXPRESSION: NULL when the span carries no time to first token.
_TTFT_PRESENCE_RE = (
    r"if\(mapContains\((?:s\.)?(?:span_attr_num|attrs_number), "
    r"'gen_ai\.server\.time_to_first_token'\), .*, null\) IS "
)


def _presence_filter(name, operator):
    return {
        "metric_type": "system_metric",
        "metric_name": name,
        "operator": operator,
        "value": None,
    }


@pytest.mark.parametrize(
    "builder_cls", [DashboardQueryBuilder, DashboardQueryBuilderV2]
)
class TestNumericSystemMetricPresenceFilters:
    @staticmethod
    def _trace_sql(builder_cls, filter_item, placement="global"):
        metric = {
            "name": "trace_count",
            "type": "system_metric",
            "aggregation": "count",
        }
        config = _single_metric_config(metric)
        if placement == "global":
            config["filters"] = [filter_item]
        else:
            metric["filters"] = [filter_item]
        sql, _ = builder_cls(config).build_metric_query(metric)
        return sql

    @staticmethod
    def _eval_sql(builder_cls, filter_item):
        metric = {
            "type": "eval_metric",
            "name": str(uuid.uuid4()),
            "aggregation": "count",
        }
        config = _single_metric_config(metric)
        config["filters"] = [filter_item]
        sql, _ = builder_cls(config).build_metric_query(metric)
        return sql

    @pytest.mark.parametrize("placement", ["global", "per-metric"])
    @pytest.mark.parametrize(
        "operator,suffix", [("is_set", "IS NOT NULL"), ("is_not_set", "IS NULL")]
    )
    @pytest.mark.parametrize("name,column", _NUMERIC_PRESENCE_COLUMNS)
    def test_trace_numeric_presence_uses_null_test(
        self, builder_cls, name, column, operator, suffix, placement
    ):
        sql = self._trace_sql(builder_cls, _presence_filter(name, operator), placement)

        assert f"{column} {suffix}" in sql
        assert f"{column} != ''" not in sql
        assert f"{column} = ''" not in sql

    def test_trace_time_to_first_token_presence_uses_the_filter_expression(
        self, builder_cls
    ):
        set_sql = self._trace_sql(
            builder_cls, _presence_filter("time_to_first_token", "is_set")
        )
        unset_sql = self._trace_sql(
            builder_cls, _presence_filter("time_to_first_token", "is_not_set")
        )

        assert re.search(_TTFT_PRESENCE_RE + "NOT NULL", set_sql)
        assert re.search(_TTFT_PRESENCE_RE + "NULL", unset_sql)
        assert "time_to_first_token'] != ''" not in set_sql
        assert "time_to_first_token'] = ''" not in unset_sql

    def test_trace_string_presence_keeps_string_templates(self, builder_cls):
        model_sql = self._trace_sql(builder_cls, _presence_filter("model", "is_set"))
        env_sql = self._trace_sql(
            builder_cls, _presence_filter("environment", "is_set")
        )

        assert "model != ''" in model_sql
        assert "model IS NOT NULL" not in model_sql
        assert "!= 'default')" in env_sql

    @pytest.mark.parametrize(
        "operator,suffix",
        [
            ("is_set", "IS NOT NULL"),
            ("is_not_null", "IS NOT NULL"),
            ("is_not_set", "IS NULL"),
            ("is_null", "IS NULL"),
        ],
    )
    def test_eval_widget_applies_numeric_presence_on_matched_spans(
        self, builder_cls, operator, suffix
    ):
        sql = self._eval_sql(builder_cls, _presence_filter("latency", operator))

        assert f"s.latency_ms {suffix}" in sql
        assert "ifNull(s.span_matched, 0) = 1" in sql

    def test_eval_widget_presence_on_ttft_string_and_environment(self, builder_cls):
        ttft_sql = self._eval_sql(
            builder_cls, _presence_filter("time_to_first_token", "is_not_set")
        )
        model_sql = self._eval_sql(builder_cls, _presence_filter("model", "is_set"))
        env_sql = self._eval_sql(builder_cls, _presence_filter("environment", "is_set"))
        qualified_ttft = _TTFT_PRESENCE_RE.replace(r"(?:s\.)?", r"s\.")

        assert re.search(qualified_ttft + "NULL", ttft_sql)
        assert "s.model != ''" in model_sql
        assert "!= 'default')" in env_sql
        for sql in (ttft_sql, model_sql, env_sql):
            assert "ifNull(s.span_matched, 0) = 1" in sql

    @pytest.mark.parametrize(
        "operator,suffix", [("is_set", "IS NOT NULL"), ("is_not_set", "IS NULL")]
    )
    def test_annotation_widget_numeric_presence_uses_null_test(
        self, builder_cls, operator, suffix
    ):
        sql = self._annotation_sql(builder_cls, _presence_filter("latency", operator))

        assert f"s.latency_ms {suffix}" in sql
        assert "s.latency_ms != ''" not in sql
        assert "s.latency_ms = ''" not in sql

    @staticmethod
    def _annotation_sql(builder_cls, filter_item):
        label_id = "44444444-4444-4444-4444-444444444444"
        config = _single_metric_config(
            {
                "id": label_id,
                "name": "quality",
                "type": "annotation_metric",
                "label_id": label_id,
                "output_type": "text",
                "aggregation": "count",
            }
        )
        config["filters"] = [filter_item]
        sql, _, _ = builder_cls(config).build_all_queries()[0]
        return sql


# Span 1 has both values, span 2 neither (TTFT key missing), span 3 holds 0 for
# both: a stored 0 is set, a missing map key is not.
_PRESENCE_SPAN_ROWS = (
    "SELECT 1 AS id, toNullable(toInt32(120)) AS latency_ms, "
    "map('gen_ai.server.time_to_first_token', 42.0) AS span_attr_num, "
    "map('x', '') AS span_attr_str "
    "UNION ALL SELECT 2, CAST(NULL AS Nullable(Int32)), map('x', 1.0), map('x', '') "
    "UNION ALL SELECT 3, toNullable(toInt32(0)), "
    "map('gen_ai.server.time_to_first_token', 0.0), map('x', '')"
)


@pytest.mark.parametrize(
    "operator,expected_ids", [("is_set", [1, 3]), ("is_not_set", [2])]
)
@pytest.mark.parametrize(
    "name,column",
    [("latency", "latency_ms"), ("time_to_first_token", "time_to_first_token")],
)
def test_numeric_presence_selects_the_right_spans_in_clickhouse(
    name, column, operator, expected_ids
):
    from conftest import _ch_test_native_client

    filter_item = _presence_filter(name, operator)
    metric = {"name": "trace_count", "type": "system_metric", "aggregation": "count"}
    config = _single_metric_config(metric)
    config["filters"] = [filter_item]
    builder = DashboardQueryBuilder(config)
    clauses, _ = builder._build_where_clauses("spans", "start_time", [], {})
    trace_predicate = next(clause for clause in clauses if column in clause)
    # The eval and annotation widgets compile the same predicate on alias s.
    span_predicate = builder._system_metric_presence_predicate(
        name,
        builder._system_metric_expression(name, alias="s"),
        operator,
        is_string=False,
    )
    sinks = TestNumericSystemMetricPresenceFilters
    assert span_predicate in sinks._eval_sql(DashboardQueryBuilder, filter_item)
    assert span_predicate in sinks._annotation_sql(DashboardQueryBuilder, filter_item)

    with _ch_test_native_client() as client:
        for predicate in (trace_predicate, span_predicate):
            rows = client.execute(
                f"SELECT id FROM ({_PRESENCE_SPAN_ROWS}) AS s "
                f"WHERE {predicate} ORDER BY id"
            )
            assert [row[0] for row in rows] == expected_ids, predicate


# CH25 spans types (v2/schema/002_spans_v2.sql): latency_ms Int32 DEFAULT 0 and
# cost Float64 DEFAULT 0. Span 2 is a span with no value, stored as the default.
_CH25_PRESENCE_SPAN_ROWS = (
    "SELECT 1 AS id, toInt32(120) AS latency_ms, toFloat64(1.5) AS cost "
    "UNION ALL SELECT 2, toInt32(0), toFloat64(0)"
)


@pytest.mark.parametrize(
    "operator,expected_ids", [("is_set", [1, 2]), ("is_not_set", [])]
)
@pytest.mark.parametrize("name,column", [("latency", "latency_ms"), ("cost", "cost")])
def test_numeric_presence_is_constant_on_ch25_span_columns(
    name, column, operator, expected_ids
):
    from conftest import _ch_test_native_client

    metric = {"name": "trace_count", "type": "system_metric", "aggregation": "count"}
    config = _single_metric_config(metric)
    config["filters"] = [_presence_filter(name, operator)]
    builder = DashboardQueryBuilderV2(config)
    clauses, _ = builder._build_where_clauses("spans", "start_time", [], {})
    predicate = next(clause for clause in clauses if clause.startswith(column))

    with _ch_test_native_client() as client:
        rows = client.execute(
            f"SELECT id FROM ({_CH25_PRESENCE_SPAN_ROWS}) AS s "
            f"WHERE {predicate} ORDER BY id"
        )

    assert [row[0] for row in rows] == expected_ids, predicate
