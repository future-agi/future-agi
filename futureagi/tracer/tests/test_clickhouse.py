"""The shared query builders: windows, filters, marks and the shape they answer in.

The file keeps the name CI knows it by. The statements run on the TrajectDB of
the settings, over a project of their own; the lists and dashboards have their
own live suites in ``tracer/services/trajectdb/tests``.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.query_builders import (
    SessionListQueryBuilder,
    SpanListQueryBuilder,
    TimeSeriesQueryBuilder,
    TraceListQueryBuilder,
)
from tracer.services.trajectdb.query_builders.base import BaseQueryBuilder
from tracer.services.trajectdb.query_builders.eval_status import (
    non_terminal_eval_marker,
)
from tracer.services.trajectdb.query_builders.filters import UnknownFilterColumnError
from tracer.services.trajectdb.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    VoiceViewListBuilder,
)
from tracer.services.trajectdb.span_reader import to_ns
from tracer.tests._tdb_seed import seed_spans

START = datetime(2026, 12, 1, 9, tzinfo=UTC)
WINDOW = (START - timedelta(hours=1), START + timedelta(hours=2))


def _filter(column, op, value, kind="text", col_type="SYSTEM_METRIC"):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": col_type,
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }


def _between(start, end, column="created_at"):
    return _filter(column, "between", [start, end], "datetime")


IN_WINDOW = _between(*(moment.isoformat() for moment in WINDOW))


# -- the marker of an eval cell that is not done -------------------------------


@pytest.mark.unit
class TestNonTerminalEvalMarker:
    """The shared list-builder resolver for non-completed eval cell state."""

    @pytest.mark.parametrize(
        "row, marker",
        [
            (
                {"skipped_count": 1, "running_count": 1, "pending_count": 1},
                {"status": "skipped"},
            ),
            ({"running_count": 1, "pending_count": 2}, {"status": "running"}),
            ({"pending_count": 3}, {"status": "pending"}),
            (
                {"skipped_count": 1, "skipped_reason": "missing attr"},
                {"status": "skipped", "skipped_reason": "missing attr"},
            ),
            ({}, None),
            ({"error_count": 5}, None),
        ],
    )
    def test_skipped_wins_over_running_over_pending(self, row, marker):
        assert non_terminal_eval_marker(row) == marker


# -- the window of a request ---------------------------------------------------


@pytest.mark.unit
class TestParseTimeRange:
    @pytest.mark.parametrize("column", ["created_at", "start_time"])
    def test_a_between_filter_is_the_window(self, column):
        item = _between("2024-01-01T00:00:00.000Z", "2024-12-31T23:59:59.000Z", column)
        assert BaseQueryBuilder.parse_time_range([item]) == (
            datetime(2024, 1, 1, tzinfo=UTC),
            datetime(2024, 12, 31, 23, 59, 59, tzinfo=UTC),
        )

    def test_two_one_sided_filters_are_a_window(self):
        start, end = BaseQueryBuilder.parse_time_range(
            [
                _filter(
                    "created_at", "greater_than", "2024-06-01T00:00:00Z", "datetime"
                ),
                _filter("created_at", "less_than", "2024-06-30T23:59:59Z", "datetime"),
            ]
        )
        assert (start.month, start.day, end.month, end.day) == (6, 1, 6, 30)

    @pytest.mark.parametrize("filters", [[], [_filter("model", "equals", "gpt-4")]])
    def test_without_a_time_filter_it_is_the_last_thirty_days(self, filters):
        start, end = BaseQueryBuilder.parse_time_range(filters)
        assert end - start == timedelta(days=30)
        assert abs(datetime.now(UTC) - end) < timedelta(seconds=5)


@pytest.mark.unit
def test_a_week_starts_on_a_monday():
    assert BaseQueryBuilder.time_bucket_expr("week") == "toMonday(start_ns)"


# -- on stored spans -----------------------------------------------------------


@pytest.fixture
def stored():
    """Three traces, a root and a model call each: one failed, one is a voice
    call, and one is another model's. A copy is in another project."""
    pid = str(uuid4())

    def pair(project, name, minute, *, status="OK", model="gpt-4", kind="agent", **more):
        at = START + timedelta(minutes=minute)
        common = {
            "project_id": project,
            "trace_id": f"{pid}-{name}",
            "trace_session_id": more.pop("session", None),
            "status": status,
        }
        return [
            {
                **common,
                "id": f"{pid}-{name}-root",
                "name": name,
                "observation_type": kind,
                "latency_ms": 1000,
                "start_time": at,
                "end_time": at + timedelta(seconds=1),
                "span_attributes": more,
            },
            {
                **common,
                "id": f"{pid}-{name}-llm",
                "parent_span_id": f"{pid}-{name}-root",
                "name": "llm",
                "observation_type": "llm",
                "model": model,
                "provider": "openai",
                "latency_ms": 400,
                "prompt_tokens": 6,
                "completion_tokens": 4,
                "total_tokens": 10,
                "cost": 0.5,
                "start_time": at,
                "end_time": at + timedelta(milliseconds=400),
            },
        ]

    call = {"call.total_turns": 7, "ended_reason": "customer-hung-up"}
    seed_spans(
        [
            *pair(pid, "good", 0, session=str(uuid4())),
            *pair(pid, "bad", 5, status="ERROR", model="claude"),
            *pair(pid, "call", 65, kind="conversation", **call),
            *pair(str(uuid4()), "good", 0),
        ]
    )
    return pid


def _rows(built):
    sql, params = built
    return get_trajectdb_client().query(sql, params).as_dicts()


@pytest.mark.django_db
class TestTimeSeries:
    def _chart(self, pid, *filters, interval="hour"):
        builder = TimeSeriesQueryBuilder(
            project_id=pid, filters=[IN_WINDOW, *filters], interval=interval
        )
        rows = _rows(builder.build())
        return builder.format_result(rows, list(rows[0]) if rows else [])

    def test_the_spans_and_their_tokens_by_the_hour(self, stored):
        chart = self._chart(stored)
        assert [point["value"] for point in chart["traffic"]] == [4, 2]
        assert [point["value"] for point in chart["tokens"]] == [20, 10]
        assert [point["value"] for point in chart["error_rate"]] == [50, 0]

    def test_a_filter_and_a_project_hold_it(self, stored):
        failed = self._chart(stored, _filter("status", "equals", "ERROR"))
        assert [point["value"] for point in failed["traffic"]] == [2]
        assert self._chart(str(uuid4()))["traffic"] == []


@pytest.mark.django_db
class TestLists:
    @pytest.mark.parametrize(
        "sort, names",
        [
            (None, ["call", "bad", "good"]),
            ([{"column_id": "name", "direction": "asc"}], ["bad", "call", "good"]),
            ([{"column_id": "name", "direction": "desc"}], ["good", "call", "bad"]),
        ],
    )
    def test_the_trace_list_pages_in_its_order(self, stored, sort, names):
        def page(number):
            builder = TraceListQueryBuilder(
                project_id=stored,
                filters=[IN_WINDOW],
                sort_params=sort,
                page_number=number,
                page_size=2,
            )
            return [row["trace_id"].removeprefix(f"{stored}-") for row in _rows(builder.build())]

        assert page(0)[:2] == names[:2]
        assert page(1) == names[2:]

    def test_several_filters_all_hold(self, stored):
        builder = SpanListQueryBuilder(
            project_id=stored,
            filters=[
                IN_WINDOW,
                _filter("model", "equals", "gpt-4"),
                _filter("total_tokens", "greater_than", 5, "number"),
                _filter("status", "not_equals", "ERROR"),
            ],
        )
        traces = {row["trace_id"] for row in _rows(builder.build())}
        assert traces == {f"{stored}-good", f"{stored}-call"}

    def test_a_filter_it_cannot_read_is_refused_not_left_out(self):
        for builder in (TraceListQueryBuilder, SpanListQueryBuilder):
            with pytest.raises(UnknownFilterColumnError):
                builder(
                    project_id="p", filters=[_filter("no_such", "equals", "x")]
                ).build()

    def test_an_unknown_session_operator_never_reads_as_equals(self):
        builder = SessionListQueryBuilder(
            project_id="p",
            filters=[_filter("duration", "definitely_not_supported", 60, "number")],
        )
        with pytest.raises(ValueError, match="definitely_not_supported"):
            builder.build()

    def test_the_nil_session_is_no_session(self, stored):
        builder = SessionListQueryBuilder(project_id=stored, filters=[IN_WINDOW])
        assert len(_rows(builder.build())) == 1

    @pytest.mark.parametrize(
        "item, found",
        [
            # API callers may leave the column's type out.
            (_filter("turn_count", "greater_than_or_equal", 7, "number", None), 1),
            (_filter("turn_count", "greater_than", 7, "number", None), 0),
            (_filter("ended_reason", "contains", "customer", "text", None), 1),
            (_filter("ended_reason", "contains", "silence", "text", None), 0),
        ],
    )
    def test_a_call_is_found_by_what_its_provider_said(self, stored, item, found):
        config = {k: v for k, v in item["filter_config"].items() if v is not None}
        builder = VoiceViewListBuilder(
            project_id=stored, filters=[IN_WINDOW, {**item, "filter_config": config}]
        )
        low, high = map(to_ns, WINDOW)
        page = builder.page_query(low_ns=low, high_ns=high, limit=10, newest_first=True)
        assert len(_rows(page)) == found


@pytest.mark.unit
def test_heavy_call_payloads_are_of_the_detail_only():
    from tracer.views.trace import TraceView

    assert {"call_logs", "raw_log"} <= set(TraceView._VOICE_CALL_HEAVY_KEYS)


# -- monitors ------------------------------------------------------------------


@pytest.mark.django_db
class TestMonitorMetrics:
    def test_build_is_not_a_read_of_its_own(self):
        with pytest.raises(NotImplementedError):
            MonitorMetricsQueryBuilder(project_id="p").build()

    @pytest.mark.parametrize(
        "metric, value",
        [
            (MonitorMetricTypeChoices.COUNT_OF_ERRORS, 2),
            (MonitorMetricTypeChoices.TOKEN_USAGE, 30),
            (MonitorMetricTypeChoices.DAILY_TOKENS_SPENT, 30),
            (MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT, 30),
            (MonitorMetricTypeChoices.LLM_RESPONSE_TIME, 400),
        ],
    )
    def test_the_value_of_a_window(self, stored, metric, value):
        builder = MonitorMetricsQueryBuilder(project_id=stored)
        [row] = _rows(builder.build_metric_value_query(metric, *WINDOW))
        assert next(iter(row.values())) == value

    @pytest.mark.parametrize("metric", MonitorMetricTypeChoices.values)
    def test_every_metric_can_be_read(self, stored, metric):
        builder = MonitorMetricsQueryBuilder(project_id=stored)
        _rows(builder.build_metric_value_query(metric, *WINDOW))
        _rows(builder.build_time_series_query(metric, *WINDOW, 3600))

    def test_a_series_has_the_tokens_of_each_step(self, stored):
        builder = MonitorMetricsQueryBuilder(project_id=stored)
        rows = _rows(builder.build_time_series_query("token_usage", *WINDOW, 3600))
        assert [row["value"] for row in rows if row["value"]] == [20, 10]

    @pytest.mark.parametrize("metric", ["unknown_metric", "evaluation_metrics"])
    def test_what_names_no_metric_or_no_eval_has_no_value(self, stored, metric):
        builder = MonitorMetricsQueryBuilder(project_id=stored)
        rows = _rows(builder.build_metric_value_query(metric, *WINDOW))
        assert all(value is None for row in rows for value in row.values())


# -- the attribute views -------------------------------------------------------


@pytest.mark.unit
def test_the_attribute_views_need_a_signed_in_user():
    from rest_framework.permissions import IsAuthenticated

    from tracer.views.span_attributes import (
        SpanAttributeDetailView,
        SpanAttributeKeysView,
        SpanAttributeValuesView,
    )

    for view in (
        SpanAttributeKeysView,
        SpanAttributeValuesView,
        SpanAttributeDetailView,
    ):
        assert IsAuthenticated in view.permission_classes
        assert hasattr(view(), "get")
