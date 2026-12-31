from __future__ import annotations

import os
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from clickhouse_driver.errors import NetworkError, ServerException

from conftest import _ch_test_native_client, _ch_test_native_port
from model_hub.selectors import eval_usage
from model_hub.selectors.eval_usage import read_eval_usage
from tracer.services.clickhouse import trace_project_scope
from tracer.services.clickhouse.client import ClickHouseClient


class _FakeClient:
    def __init__(
        self,
        *,
        total_runs=9,
        avg_duration=0.25,
        avg_score=0.75,
    ):
        self.calls = []
        self.lock = threading.Lock()
        self.total_runs = total_runs
        self.avg_duration = avg_duration
        self.avg_score = avg_score

    def execute_read(self, query, params, *, timeout_ms, settings):
        with self.lock:
            self.calls.append((query, params, timeout_ms, settings))
        if "AS total_runs" in query:
            return [(self.total_runs,)], [], 1.0
        if "toStartOfInterval" in query:
            return (
                [
                    (
                        datetime(2026, 8, 1, tzinfo=UTC),
                        3,
                        self.avg_duration * 3,
                        3,
                        self.avg_score * 3,
                        3,
                        2,
                        1,
                    )
                ],
                [],
                1.0,
            )
        if "AS older_count" in query and "AS newer_count" in query:
            return [(1, 2)], [], 1.0
        if "AS page_window_count" in query:
            return [(3,)], [], 1.0
        row_count = min(int(params.get("page_selection_limit", 1)), 3)
        return (
            [
                (
                    str(uuid.uuid4()),
                    '"{\\"output\\":{\\"output\\":0.75}}"',
                    "success",
                    datetime(2026, 8, 1, tzinfo=UTC),
                )
                for _ in range(row_count)
            ],
            [],
            1.0,
        )


class _TimestampClient(_FakeClient):
    """Return naive or missing ClickHouse timestamps for read-boundary tests."""

    def __init__(self, created_at):
        super().__init__()
        self.created_at = created_at

    def execute_read(self, query, params, *, timeout_ms, settings):
        rows, columns, elapsed = super().execute_read(
            query,
            params,
            timeout_ms=timeout_ms,
            settings=settings,
        )
        if "toStartOfInterval" in query and rows:
            bucket = rows[0][0].replace(tzinfo=None)
            rows[0] = (bucket, *rows[0][1:])
        elif "toString(log_id)" in query:
            rows = [(*row[:3], self.created_at, *row[4:]) for row in rows]
        return rows, columns, elapsed


class _HeavyFullWindowClient:
    def __init__(self, *, start: datetime, end: datetime, total_rows: int):
        self.start = start
        self.end = end
        self.total_rows = total_rows
        self.calls = []

    def execute_read(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, dict(params), timeout_ms, settings))
        if "AS total_runs" in query:
            return [(self.total_rows,)], [], 1.0
        if "toStartOfInterval" in query:
            return (
                [
                    (
                        params["start_date"],
                        self.total_rows,
                        self.total_rows * 2.0,
                        self.total_rows,
                        self.total_rows * 0.5,
                        self.total_rows,
                        self.total_rows,
                        0,
                    )
                ],
                [],
                1.0,
            )
        if "AS older_count" in query and "AS newer_count" in query:
            newer = self.total_rows // 2
            return [(self.total_rows - newer, newer)], [], 1.0
        if "AS page_window_count" in query:
            return [(self.total_rows,)], [], 1.0
        if "SELECT min(id), max(id), count()" in query:
            return [(1, self.total_rows, self.total_rows)], [], 1.0
        count = min(
            int(params.get("page_selection_limit", 0)),
            self.total_rows,
        )
        return (
            [
                (
                    str(uuid.uuid4()),
                    {},
                    "success",
                    params["end_date"] - timedelta(microseconds=index + 1),
                )
                for index in range(count)
            ],
            [],
            1.0,
        )


class _DenseSeekClient:
    def __init__(self, *, start: datetime, end: datetime, total_rows: int):
        self.start = start
        self.end = end
        self.total_rows = total_rows
        self.calls = []

    def _window_count(self, start: datetime, end: datetime) -> int:
        full_width = self.end - self.start
        if full_width <= timedelta(0):
            return self.total_rows
        fraction = (end - start) / full_width
        return max(0, round(self.total_rows * fraction))

    def execute_read(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, dict(params), timeout_ms, settings))
        if "AS total_runs" in query:
            return [(self.total_rows,)], [], 1.0
        if "toStartOfInterval" in query:
            return (
                [
                    (
                        self.start,
                        self.total_rows,
                        float(self.total_rows),
                        self.total_rows,
                        float(self.total_rows),
                        self.total_rows,
                        self.total_rows,
                        0,
                    )
                ],
                [],
                1.0,
            )
        if "AS older_count" in query and "AS newer_count" in query:
            midpoint = params["page_window_midpoint"]
            older = self._window_count(params["page_window_start"], midpoint)
            newer = self._window_count(midpoint, params["page_window_end"])
            return [(older, newer)], [], 1.0
        if "AS page_window_count" in query:
            return (
                [
                    (
                        self._window_count(
                            params["page_window_start"],
                            params["page_window_end"],
                        ),
                    )
                ],
                [],
                1.0,
            )
        if "SELECT min(id), max(id), count()" in query:
            return [(1, self.total_rows, self.total_rows)], [], 1.0
        if "AS lower_count" in query and "AS upper_count" in query:
            low = int(params["page_id_low"])
            high = int(params["page_id_high"])
            midpoint = int(params["page_id_midpoint"])
            return (
                [
                    (
                        max(0, min(high, midpoint) - low + 1),
                        max(0, high - max(low, midpoint + 1) + 1),
                    )
                ],
                [],
                1.0,
            )

        requested = int(params["page_selection_limit"])
        if "page_seek_created_at" in params:
            available = requested
        elif "page_id_low" in params and "page_id_high" in params:
            available = int(params["page_id_high"]) - int(params["page_id_low"]) + 1
        else:
            available = self._window_count(
                params["page_window_start"],
                params["page_window_end"],
            )
        count = min(requested, available)
        return (
            [
                (
                    str(uuid.uuid4()),
                    {"selection_rank": index},
                    "success",
                    params["page_window_end"] - timedelta(microseconds=1),
                )
                for index in range(count)
            ],
            [],
            1.0,
        )


@pytest.mark.unit
def test_eval_usage_queries_are_project_scoped_bounded_and_page_only(monkeypatch):
    fake = _FakeClient()
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)
    now = datetime(2026, 8, 2, tzinfo=UTC)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=now - timedelta(days=30),
        end_date=now,
        bucket_minutes=1440,
        page=0,
        page_size=25,
    )

    assert result.total_runs == 9
    assert result.completeness == eval_usage.EvalUsageReadCompleteness.COMPLETE
    assert result.unavailable_fields == ()
    assert result.runs_period == 3
    assert result.logs[0].config == {"output": {"output": 0.75}}
    assert len(fake.calls) == 3
    assert all("usage_version_ceiling" not in query for query, *_ in fake.calls)
    for query, params, timeout_ms, settings in fake.calls:
        assert timeout_ms is None
        assert settings["max_execution_time"] == settings["max_result_rows"] == 0
        assert settings["max_bytes_to_read"] == settings["max_result_bytes"] == 0
        assert "additional_table_filters" not in settings
        assert "usage_apicalllog FINAL" not in query
        assert "PREWHERE organization_id = toUUID" in query
        assert "workspace_id = toUUID" in query
        assert "source_id = %(template_id)s" in query
        assert "ORDER BY _peerdb_version DESC" in query
        assert "LIMIT 1 BY id" in query
        assert "WHERE _peerdb_is_deleted = 0 AND deleted = 0" in query
        assert params["project_ids"]
    page_query = next(query for query, *_ in fake.calls if "toString(log_id)" in query)
    assert "LIMIT %(page_selection_limit)s" in page_query
    assert " OFFSET " not in page_query
    total_query = next(query for query, *_ in fake.calls if "AS total_runs" in query)
    assert "trace_dict" not in total_query
    assert "FROM traces" not in total_query
    assert "IN %(project_ids)s" not in total_query
    assert "created_at >=" not in total_query
    assert "created_at <" not in total_query
    period_queries = [query for query, *_ in fake.calls if "AS total_runs" not in query]
    assert all(
        "trace_dict" not in query
        and "FROM traces" in query
        and "INNER JOIN (" not in query
        # One scan of the readable projects only.
        and "PREWHERE trace_project_scan.project_id IN %(project_ids)s" in query
        and "outside_project_ids" not in query
        and "trace_scan_project_ids" not in query
        # The candidates prune the (project_id, id) key, not a join.
        and "AND trace_project_scan.id IN (" in query
        and "SELECT DISTINCT toUUIDOrZero(eval_trace_id) AS trace_id" in query
        and "GROUP BY trace_project_scan.id, trace_project_scan.project_id" in query
        and "LEFT JOIN (" in query
        and "readable_trace_projects.trace_id" in query
        and "toUUIDOrZero(current_usage.eval_trace_id)" in query
        # A log that recorded its project is listed by that project only;
        # an older log by the rule Usage had before sources were recorded
        # (the trace held by exactly one configured readable project).
        and "AS eval_source_project_id" in query
        and "has(\n                    readable_trace_projects.live_project_ids,"
        in query
        and "countIf(project_id IN %(configured_project_ids)s) = 1" in query
        and "readable_trace_projects.configured_live = 1" in query
        and query.count("FROM usage_apicalllog") == 2
        and query.index("LIMIT 1 BY id")
        < query.index("readable_trace_projects.live_project_ids")
        for query in period_queries
    )
    chart_query = next(
        query for query in period_queries if "toStartOfInterval" in query
    )
    assert "created_at >= %(start_date)s" in chart_query
    assert "created_at < %(end_date)s" in chart_query
    assert "created_at >= %(page_window_start)s" in page_query
    assert "created_at < %(page_window_end)s" in page_query


@pytest.mark.unit
def test_eval_usage_normalizes_clickhouse_timestamps_to_utc_and_keeps_none(
    monkeypatch,
):
    naive = datetime(2026, 8, 1, 12, 34, 56)
    fake = _TimestampClient(naive)
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)
    now = datetime(2026, 8, 2, tzinfo=UTC)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=now - timedelta(days=30),
        end_date=now,
        bucket_minutes=1440,
        page=0,
        page_size=25,
    )

    assert result.chart[0].bucket.isoformat().endswith("+00:00")
    assert result.logs[0].created_at.isoformat().endswith("+00:00")

    none_fake = _TimestampClient(None)
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: none_fake)
    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=now - timedelta(days=30),
        end_date=now,
        bucket_minutes=1440,
        page=0,
        page_size=25,
    )
    assert result.logs[0].created_at is None


@pytest.mark.unit
def test_eval_usage_heavy_12m_uses_three_full_window_statements(monkeypatch):
    end = datetime(2026, 8, 1, tzinfo=UTC)
    start = end - timedelta(days=365)
    fake = _HeavyFullWindowClient(
        start=start,
        end=end,
        total_rows=12_000_000,
    )
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=start,
        end_date=end,
        bucket_minutes=1440,
        page=0,
        page_size=25,
    )

    total_calls = [call for call in fake.calls if "AS total_runs" in call[0]]
    chart_calls = [call for call in fake.calls if "toStartOfInterval" in call[0]]
    page_calls = [call for call in fake.calls if "toString(log_id)" in call[0]]
    assert len(fake.calls) == 3
    assert len(total_calls) == 1
    assert len(chart_calls) == 1
    assert len(page_calls) == 1
    assert result.total_runs == 12_000_000
    assert result.runs_period == 12_000_000
    assert len(result.logs) == 25
    assert result.completeness == eval_usage.EvalUsageReadCompleteness.COMPLETE
    assert all(
        call_params["start_date"] == start
        and call_params["end_date"] == end
        and "partition_start" not in call_params
        and "partition_end" not in call_params
        and "additional_table_filters" not in call_settings
        for _query, call_params, _timeout, call_settings in fake.calls
    )
    assert all(
        call_settings["max_rows_to_read"] == 0
        and call_settings["max_memory_usage"] == 36 * 1024 * 1024 * 1024
        for _query, _params, _timeout, call_settings in fake.calls
    )


@pytest.mark.unit
def test_eval_usage_one_day_range_excludes_the_next_midnight(monkeypatch):
    """A one-day pick is [day, next day): the end bound is exclusive, so a run
    at exactly the next midnight belongs to the next day."""

    fake = _FakeClient()
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)
    start = datetime(2026, 8, 12, tzinfo=UTC)
    end = start + timedelta(days=1)

    read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=None,
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=start,
        end_date=end,
        bucket_minutes=1440,
        page=0,
        page_size=25,
    )

    period_calls = [call for call in fake.calls if "AS total_runs" not in call[0]]
    assert period_calls
    for query, params, *_ in period_calls:
        assert params["start_date"] == start
        assert params["end_date"] == end
        if "toStartOfInterval" in query:
            assert "created_at < %(end_date)s" in query
        else:
            assert params["page_window_end"] == end


@pytest.mark.unit
def test_eval_usage_page_n_uses_bounded_seek_without_offset(monkeypatch):
    start = datetime(2026, 5, 1, tzinfo=UTC)
    end = start + timedelta(days=93)
    fake = _HeavyFullWindowClient(
        start=start,
        end=end,
        total_rows=50,
    )
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=start,
        end_date=end,
        bucket_minutes=1440,
        page=1,
        page_size=15,
    )

    page_calls = [call for call in fake.calls if "toString(log_id)" in call[0]]
    seek_calls = [call for call in fake.calls if "AS older_count" in call[0]]
    assert len(result.logs) == 15
    assert len(page_calls) == 1
    assert len(seek_calls) == 1
    assert page_calls[0][1]["page_selection_limit"] == 30
    assert "partition_start" not in page_calls[0][1]
    assert "partition_end" not in page_calls[0][1]
    assert all(" OFFSET " not in query for query, *_ in fake.calls)
    assert all("page_offset" not in params for _query, params, *_ in fake.calls)


@pytest.mark.unit
def test_eval_usage_deep_page_seeks_to_small_time_leaf(monkeypatch):
    start = datetime(2025, 8, 1, tzinfo=UTC)
    end = start + timedelta(days=365)
    fake = _DenseSeekClient(start=start, end=end, total_rows=50_000)
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=start,
        end_date=end,
        bucket_minutes=1440,
        page=1200,
        page_size=25,
    )

    seek_calls = [call for call in fake.calls if "AS older_count" in call[0]]
    page_calls = [call for call in fake.calls if "toString(log_id)" in call[0]]
    assert len(result.logs) == 25
    assert result.completeness == eval_usage.EvalUsageReadCompleteness.COMPLETE
    assert result.unavailable_fields == ()
    assert len(seek_calls) == 3
    assert len(page_calls) == 1
    assert page_calls[0][1]["page_selection_limit"] == 5025
    assert page_calls[0][1]["page_selection_limit"] <= (
        eval_usage._MAX_PAGE_SELECTION_ROWS + 25
    )
    assert all(" OFFSET " not in query for query, *_ in fake.calls)
    assert all("SAMPLE" not in query.upper() for query, *_ in fake.calls)
    assert all(
        "additional_table_filters" not in settings for *_, settings in fake.calls
    )
    assert all(
        "FROM traces" in query
        and "AND trace_project_scan.id IN (" in query
        and query.count("FROM usage_apicalllog") == 2
        for query, *_ in seek_calls + page_calls
    )
    assert len([call for call in fake.calls if "toStartOfInterval" in call[0]]) == 1


@pytest.mark.unit
def test_eval_usage_same_microsecond_deep_page_seeks_by_id(monkeypatch):
    start = datetime(2026, 8, 1, tzinfo=UTC)
    end = start + timedelta(microseconds=1)
    fake = _DenseSeekClient(start=start, end=end, total_rows=50_000)
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=None,
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=start,
        end_date=end,
        bucket_minutes=60,
        page=1200,
        page_size=25,
    )

    id_seek_calls = [call for call in fake.calls if "AS lower_count" in call[0]]
    page_calls = [call for call in fake.calls if "toString(log_id)" in call[0]]
    assert len(result.logs) == 25
    assert len(id_seek_calls) == 3
    assert len(page_calls) == 1
    assert page_calls[0][1]["page_id_low"] == 18_751
    assert page_calls[0][1]["page_id_high"] == 25_000
    assert page_calls[0][1]["page_selection_limit"] == 5025
    assert "id >= %(page_id_low)s" in page_calls[0][0]
    assert "id <= %(page_id_high)s" in page_calls[0][0]
    assert all(" OFFSET " not in query for query, *_ in fake.calls)


@pytest.mark.unit
def test_eval_usage_page_fills_exactly_across_seek_leaf_boundary(monkeypatch):
    start = datetime(2025, 8, 1, tzinfo=UTC)
    end = start + timedelta(days=365)
    fake = _DenseSeekClient(start=start, end=end, total_rows=30_010)
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=None,
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=start,
        end_date=end,
        bucket_minutes=1440,
        page=600,
        page_size=25,
    )

    page_calls = [call for call in fake.calls if "toString(log_id)" in call[0]]
    assert len(result.logs) == 25
    assert len(page_calls) == 2
    assert page_calls[0][1]["page_selection_limit"] > 7_500
    assert page_calls[0][1]["page_selection_limit"] <= (
        eval_usage._MAX_PAGE_SELECTION_ROWS + 25
    )
    assert page_calls[1][1]["page_selection_limit"] < 25
    assert "created_at < %(page_seek_created_at)s" in page_calls[1][0]
    assert all(" OFFSET " not in query for query, *_ in fake.calls)


@pytest.mark.unit
def test_eval_usage_maps_one_exact_chart_aggregate(monkeypatch):
    start = datetime(2026, 8, 1, tzinfo=UTC)
    end = start + timedelta(days=2)

    class ExactAggregateClient(_HeavyFullWindowClient):
        def execute_read(self, query, params, *, timeout_ms, settings):
            if "toStartOfInterval" in query:
                self.calls.append((query, dict(params), timeout_ms, settings))
                return (
                    [
                        (
                            start,
                            5,
                            13.0,
                            5,
                            3.0,
                            5,
                            3,
                            2,
                        )
                    ],
                    [],
                    1.0,
                )
            return super().execute_read(
                query,
                params,
                timeout_ms=timeout_ms,
                settings=settings,
            )

    fake = ExactAggregateClient(start=start, end=end, total_rows=5)
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=None,
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=start,
        end_date=end,
        bucket_minutes=1440,
        page=0,
        page_size=5,
    )

    assert result.runs_period == 5
    assert len(result.chart) == 1
    assert result.chart[0].calls == 5
    assert result.chart[0].avg_duration == pytest.approx(13.0 / 5.0)
    assert result.chart[0].avg_score == pytest.approx(3.0 / 5.0)
    assert result.chart[0].pass_count == 3
    assert result.chart[0].fail_count == 2
    assert len(result.logs) == 5
    assert len(fake.calls) == 3


@pytest.mark.unit
def test_eval_usage_full_window_budget_failure_is_not_split_or_published(monkeypatch):
    start = datetime(2026, 8, 1, tzinfo=UTC)
    end = start + timedelta(days=2)

    class FullWindowFailureClient(_HeavyFullWindowClient):
        def execute_read(self, query, params, *, timeout_ms, settings):
            if "toStartOfInterval" in query:
                self.calls.append((query, dict(params), timeout_ms, settings))
                raise ServerException("full window exceeds budget", code=241)
            return super().execute_read(
                query,
                params,
                timeout_ms=timeout_ms,
                settings=settings,
            )

    fake = FullWindowFailureClient(start=start, end=end, total_rows=2)
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)

    with pytest.raises(eval_usage.EvalUsageReadError) as raised:
        read_eval_usage(
            organization_id=str(uuid.uuid4()),
            workspace_id=None,
            project_ids=[str(uuid.uuid4())],
            configured_project_ids=(),
            template_id=str(uuid.uuid4()),
            start_date=start,
            end_date=end,
            bucket_minutes=1440,
            page=0,
            page_size=25,
        )

    assert raised.value.code == eval_usage.EvalUsageReadErrorCode.DEADLINE_EXCEEDED
    assert raised.value.operations == ("chart",)
    assert len([call for call in fake.calls if "toStartOfInterval" in call[0]]) == 1
    assert not any("toString(log_id)" in call[0] for call in fake.calls)


@pytest.mark.unit
def test_latest_trace_project_relation_requires_finite_candidates():
    with pytest.raises(ValueError, match="bounded trace-ID candidate"):
        trace_project_scope.latest_live_trace_projects_sql(candidate_trace_ids_sql="")
    with pytest.raises(ValueError, match="bounded trace-ID candidate"):
        trace_project_scope.live_trace_project_sets_sql(candidate_trace_ids_sql="")


@pytest.mark.unit
def test_eval_usage_exact_total_can_be_zero(monkeypatch):
    fake = _FakeClient(total_runs=0)
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)
    now = datetime(2026, 8, 2, tzinfo=UTC)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=now - timedelta(days=1),
        end_date=now,
        bucket_minutes=60,
        page=0,
        page_size=25,
    )

    assert result.total_runs == 0
    assert result.completeness == eval_usage.EvalUsageReadCompleteness.COMPLETE
    assert result.unavailable_fields == ()
    assert len(fake.calls) == 1
    assert "AS total_runs" in fake.calls[0][0]


@pytest.mark.unit
def test_eval_usage_normalizes_non_finite_empty_averages(monkeypatch):
    fake = _FakeClient(avg_duration=float("nan"), avg_score=float("inf"))
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)
    now = datetime(2026, 8, 2, tzinfo=UTC)

    result = read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=str(uuid.uuid4()),
        project_ids=[str(uuid.uuid4())],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=now - timedelta(days=1),
        end_date=now,
        bucket_minutes=60,
        page=0,
        page_size=25,
    )

    assert result.chart[0].avg_duration is None
    assert result.chart[0].avg_score is None


@pytest.mark.unit
def test_eval_usage_checks_admission_after_client_acquisition(monkeypatch):
    fake = _FakeClient()
    clock = [0.0]

    def acquire_client():
        clock[0] = 1.0
        return fake

    monkeypatch.setattr(eval_usage.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(eval_usage, "READ_TIMEOUT_MS", 75)
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", acquire_client)
    now = datetime(2026, 8, 2, tzinfo=UTC)

    with pytest.raises(eval_usage.EvalUsageReadError) as raised:
        read_eval_usage(
            organization_id=str(uuid.uuid4()),
            workspace_id=str(uuid.uuid4()),
            project_ids=[str(uuid.uuid4())],
            configured_project_ids=(),
            template_id=str(uuid.uuid4()),
            start_date=now - timedelta(days=1),
            end_date=now,
            bucket_minutes=60,
            page=0,
            page_size=25,
        )

    assert raised.value.code == eval_usage.EvalUsageReadErrorCode.DEADLINE_EXCEEDED
    assert fake.calls == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        (
            ServerException("private timeout query", code=159),
            eval_usage.EvalUsageReadErrorCode.DEADLINE_EXCEEDED,
        ),
        (
            NetworkError("private network detail"),
            eval_usage.EvalUsageReadErrorCode.QUERY_FAILED,
        ),
    ],
)
def test_eval_usage_clickhouse_failures_are_typed(monkeypatch, failure, expected_code):
    class FailingClient:
        def execute_read(self, *_args, **_kwargs):
            raise failure

    monkeypatch.setattr(eval_usage, "get_clickhouse_client", FailingClient)
    now = datetime(2026, 8, 2, tzinfo=UTC)

    with pytest.raises(eval_usage.EvalUsageReadError) as raised:
        read_eval_usage(
            organization_id=str(uuid.uuid4()),
            workspace_id=str(uuid.uuid4()),
            project_ids=[str(uuid.uuid4())],
            configured_project_ids=(),
            template_id=str(uuid.uuid4()),
            start_date=now - timedelta(days=1),
            end_date=now,
            bucket_minutes=60,
            page=0,
            page_size=25,
        )

    assert raised.value.code == expected_code
    assert raised.value.operations == ("total",)


@pytest.mark.unit
def test_eval_usage_programming_defect_re_raises_original_type(monkeypatch):
    class BuggyClient:
        def execute_read(self, *_args, **_kwargs):
            raise KeyError("application bug")

    monkeypatch.setattr(eval_usage, "get_clickhouse_client", BuggyClient)
    now = datetime(2026, 8, 2, tzinfo=UTC)

    with pytest.raises(KeyError, match="application bug"):
        read_eval_usage(
            organization_id=str(uuid.uuid4()),
            workspace_id=str(uuid.uuid4()),
            project_ids=[str(uuid.uuid4())],
            configured_project_ids=(),
            template_id=str(uuid.uuid4()),
            start_date=now - timedelta(days=1),
            end_date=now,
            bucket_minutes=60,
            page=0,
            page_size=25,
        )


@pytest.mark.unit
def test_eval_usage_empty_project_set_fails_closed_for_trace_rows(monkeypatch):
    fake = _FakeClient()
    monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: fake)
    now = datetime(2026, 8, 2, tzinfo=UTC)

    read_eval_usage(
        organization_id=str(uuid.uuid4()),
        workspace_id=None,
        project_ids=[],
        configured_project_ids=(),
        template_id=str(uuid.uuid4()),
        start_date=now - timedelta(days=1),
        end_date=now,
        bucket_minutes=60,
        page=0,
        page_size=25,
    )

    assert all(
        params["project_ids"] == ("00000000-0000-0000-0000-000000000000",)
        for _query, params, _timeout, _settings in fake.calls
    )


@pytest.fixture(scope="module")
def ch_client():
    with _ch_test_native_client() as client:
        yield client


def _sidecar_reader(ch_client) -> ClickHouseClient:
    """The selector's real reader, signed in exactly as ``ch_client`` is.

    A sidecar may have its own ``CH25_USER`` and ``CH25_PASSWORD``; the reader
    takes the fixture's resolved host, port, user and password instead of the
    application's ClickHouse settings.
    """

    host, port = ch_client.connection.hosts[0]
    return ClickHouseClient(
        host=host,
        port=port,
        user=ch_client.connection.user,
        password=ch_client.connection.password,
        database=ch_client.connection.database,
    )


@pytest.mark.integration
def test_eval_usage_real_ch25_latest_tombstone_and_project_scope(
    ch_client,
    monkeypatch,
):
    suffix = uuid.uuid4().hex[:10]
    usage_table = f"_test_eval_usage_{suffix}"
    trace_source = f"_test_eval_usage_trace_{suffix}"
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    project_id = uuid.uuid4()
    other_project_id = uuid.uuid4()
    template_id = str(uuid.uuid4())
    trace_id = uuid.uuid4()
    other_trace_id = uuid.uuid4()
    now = datetime.now(UTC).replace(microsecond=0)

    ch_client.execute(
        f"""
        CREATE TABLE {usage_table} (
            id Int64,
            log_id UUID,
            organization_id UUID,
            workspace_id Nullable(UUID),
            source_id String,
            status String,
            config String,
            eval_trace_id String,
            deleted UInt8,
            created_at DateTime64(6, 'UTC'),
            _peerdb_synced_at DateTime64(6, 'UTC'),
            _peerdb_is_deleted UInt8,
            _peerdb_version Int64
        ) ENGINE = MergeTree
        -- Match the live historical table layout. The selector must not rely
        -- on tenant/source/time being part of the primary key.
        ORDER BY id
        """
    )
    ch_client.execute(
        f"""
        CREATE TABLE {trace_source} (
            id UUID,
            project_id UUID,
            is_deleted UInt8,
            _version UInt64
        ) ENGINE = ReplacingMergeTree(_version, is_deleted)
        ORDER BY (project_id, id)
        """
    )
    try:
        ch_client.execute(
            f"INSERT INTO {trace_source} VALUES",
            [
                (trace_id, project_id, 0, 1),
                (other_trace_id, other_project_id, 0, 1),
            ],
        )
        rows = [
            # Live selected-project trace row.
            (
                1,
                uuid.uuid4(),
                organization_id,
                workspace_id,
                template_id,
                "success",
                '{"duration":0.25,"output":{"output":0.85}}',
                str(trace_id),
                0,
                now - timedelta(hours=2),
                now - timedelta(hours=2),
                0,
                1,
            ),
            # Older live version followed by a tombstone: must not resurrect.
            (
                2,
                uuid.uuid4(),
                organization_id,
                workspace_id,
                template_id,
                "success",
                '{"output":{"output":"Passed"}}',
                str(trace_id),
                0,
                now - timedelta(hours=1),
                now - timedelta(hours=1),
                0,
                1,
            ),
            (
                2,
                uuid.uuid4(),
                organization_id,
                workspace_id,
                template_id,
                "success",
                '{"output":{"output":"Passed"}}',
                str(trace_id),
                1,
                now - timedelta(hours=1),
                now - timedelta(minutes=59),
                1,
                2,
            ),
            # Sibling-project trace row: project dictionary must exclude it.
            (
                3,
                uuid.uuid4(),
                organization_id,
                workspace_id,
                template_id,
                "success",
                '{"output":{"output":"Failed"}}',
                str(other_trace_id),
                0,
                now - timedelta(minutes=30),
                now - timedelta(minutes=30),
                0,
                1,
            ),
            # Non-trace playground row retains historical usage semantics.
            (
                4,
                uuid.uuid4(),
                organization_id,
                workspace_id,
                template_id,
                "success",
                '{"response_time":250,"output":{"output":{"label":"Passed","score":1.0}}}',
                "",
                0,
                now - timedelta(minutes=15),
                now - timedelta(minutes=15),
                0,
                1,
            ),
        ]
        ch_client.execute(f"INSERT INTO {usage_table} VALUES", rows)
        monkeypatch.setattr(eval_usage, "_USAGE_TABLE", usage_table)
        monkeypatch.setattr(trace_project_scope, "_TRACE_TABLE", trace_source)
        read_client = ClickHouseClient(
            host=os.environ.get("CH25_HOST", "127.0.0.1"),
            port=_ch_test_native_port().port,
            database="default",
        )
        monkeypatch.setattr(
            eval_usage,
            "get_clickhouse_client",
            lambda: read_client,
        )

        result = read_eval_usage(
            organization_id=str(organization_id),
            workspace_id=str(workspace_id),
            project_ids=[str(project_id)],
            # These rows recorded no project (older logs): dev's rule decides,
            # over the readable projects that run the eval.
            configured_project_ids=[str(project_id)],
            template_id=template_id,
            start_date=now - timedelta(days=1),
            end_date=now,
            bucket_minutes=60,
            page=0,
            page_size=25,
        )

        # total_runs preserves the original org/workspace/template contract,
        # so it includes the live sibling-project row as well as the two rows
        # rendered by the project-scoped selected-period response.
        assert result.total_runs == 3
        assert result.completeness == eval_usage.EvalUsageReadCompleteness.COMPLETE
        assert result.unavailable_fields == ()
        assert result.runs_period == 2
        assert len(result.logs) == 2
        assert sum(bucket.calls for bucket in result.chart) == 2
    finally:
        if "read_client" in locals():
            read_client.close()
        ch_client.execute(f"DROP TABLE IF EXISTS {trace_source}")
        ch_client.execute(f"DROP TABLE IF EXISTS {usage_table}")


@pytest.mark.integration
def test_eval_usage_real_ch25_counts_only_successful_runs(ch_client, monkeypatch):
    """Usage is successful runs only, decided on each run's newest version.

    An error that was a success in an older CDC version must not resurrect,
    and an in-flight run that later succeeded must count.
    """

    suffix = uuid.uuid4().hex[:10]
    usage_table = f"_test_eval_usage_success_{suffix}"
    trace_source = f"_test_eval_usage_success_trace_{suffix}"
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    template_id = str(uuid.uuid4())
    now = datetime.now(UTC).replace(microsecond=0)
    log_ids = {name: uuid.uuid4() for name in ("old", "retried", "recent")}

    def row(row_id, log_id, status, minutes_ago, version, config="{}"):
        created_at = now - timedelta(minutes=minutes_ago)
        return (
            row_id,
            log_id,
            organization_id,
            workspace_id,
            template_id,
            status,
            config,
            "",
            0,
            created_at,
            created_at + timedelta(seconds=version),
            0,
            version,
        )

    ch_client.execute(
        f"""
        CREATE TABLE {usage_table} (
            id Int64,
            log_id UUID,
            organization_id UUID,
            workspace_id Nullable(UUID),
            source_id String,
            status String,
            config String,
            eval_trace_id String,
            deleted UInt8,
            created_at DateTime64(6, 'UTC'),
            _peerdb_synced_at DateTime64(6, 'UTC'),
            _peerdb_is_deleted UInt8,
            _peerdb_version Int64
        ) ENGINE = MergeTree
        ORDER BY id
        """
    )
    ch_client.execute(
        f"""
        CREATE TABLE {trace_source} (
            id UUID,
            project_id UUID,
            is_deleted UInt8,
            _version UInt64
        ) ENGINE = ReplacingMergeTree(_version, is_deleted)
        ORDER BY (project_id, id)
        """
    )
    try:
        passed = '{"output":{"output":"Passed"}}'
        ch_client.execute(
            f"INSERT INTO {usage_table} VALUES",
            [
                row(1, log_ids["old"], "success", 180, 1, passed),
                # Evaluator failure and a validation rejection.
                row(2, uuid.uuid4(), "error", 120, 1),
                row(3, uuid.uuid4(), "error", 110, 1),
                # Still running.
                row(4, uuid.uuid4(), "processing", 100, 1),
                # Newest version is an error: the older success must not count.
                row(5, uuid.uuid4(), "success", 90, 1, passed),
                row(5, uuid.uuid4(), "error", 90, 2),
                # Newest version settled as a success.
                row(6, log_ids["retried"], "processing", 60, 1),
                row(6, log_ids["retried"], "success", 60, 2, passed),
                row(7, log_ids["recent"], "success", 30, 1, passed),
            ],
        )
        monkeypatch.setattr(eval_usage, "_USAGE_TABLE", usage_table)
        monkeypatch.setattr(trace_project_scope, "_TRACE_TABLE", trace_source)
        read_client = ClickHouseClient(
            host=os.environ.get("CH25_HOST", "127.0.0.1"),
            port=_ch_test_native_port().port,
            database="default",
        )
        monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: read_client)

        def read(page, page_size):
            return read_eval_usage(
                organization_id=str(organization_id),
                workspace_id=str(workspace_id),
                project_ids=[],
                configured_project_ids=(),
                template_id=template_id,
                start_date=now - timedelta(days=1),
                end_date=now,
                bucket_minutes=60,
                page=page,
                page_size=page_size,
            )

        result = read(page=0, page_size=25)

        assert result.total_runs == 3
        assert result.runs_period == 3
        assert sum(bucket.calls for bucket in result.chart) == 3
        assert sum(bucket.pass_count for bucket in result.chart) == 3
        assert [log.log_id for log in result.logs] == [
            str(log_ids["recent"]),
            str(log_ids["retried"]),
            str(log_ids["old"]),
        ]
        assert {log.status for log in result.logs} == {"success"}

        # A deep page seeks through the same successful rows only.
        second = read(page=1, page_size=1)
        assert [log.log_id for log in second.logs] == [str(log_ids["retried"])]
    finally:
        if "read_client" in locals():
            read_client.close()
        ch_client.execute(f"DROP TABLE IF EXISTS {trace_source}")
        ch_client.execute(f"DROP TABLE IF EXISTS {usage_table}")


@pytest.mark.integration
def test_eval_usage_real_ch25_reads_a_sub_second_end_exactly(ch_client, monkeypatch):
    """[start, start + 1 microsecond) holds the run at start, not the one after.

    clickhouse-driver drops a datetime's microseconds, which would make both
    bounds ``start`` and the window empty.
    """

    suffix = uuid.uuid4().hex[:10]
    usage_table = f"_test_eval_usage_subsecond_{suffix}"
    trace_source = f"_test_eval_usage_subsecond_trace_{suffix}"
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    template_id = str(uuid.uuid4())
    start = datetime(2026, 8, 12, tzinfo=UTC)
    at_start = uuid.uuid4()
    after_end = uuid.uuid4()

    def row(row_id, log_id, created_at):
        return (
            row_id,
            log_id,
            organization_id,
            workspace_id,
            template_id,
            "success",
            '{"output":{"output":"Passed"}}',
            "",
            0,
            created_at,
            created_at,
            0,
            1,
        )

    ch_client.execute(
        f"""
        CREATE TABLE {usage_table} (
            id Int64,
            log_id UUID,
            organization_id UUID,
            workspace_id Nullable(UUID),
            source_id String,
            status String,
            config String,
            eval_trace_id String,
            deleted UInt8,
            created_at DateTime64(6, 'UTC'),
            _peerdb_synced_at DateTime64(6, 'UTC'),
            _peerdb_is_deleted UInt8,
            _peerdb_version Int64
        ) ENGINE = MergeTree
        ORDER BY id
        """
    )
    ch_client.execute(
        f"""
        CREATE TABLE {trace_source} (
            id UUID,
            project_id UUID,
            is_deleted UInt8,
            _version UInt64
        ) ENGINE = ReplacingMergeTree(_version, is_deleted)
        ORDER BY (project_id, id)
        """
    )
    try:
        ch_client.execute(
            f"INSERT INTO {usage_table} VALUES",
            [
                row(1, at_start, start),
                row(2, after_end, start + timedelta(microseconds=1)),
            ],
        )
        monkeypatch.setattr(eval_usage, "_USAGE_TABLE", usage_table)
        monkeypatch.setattr(trace_project_scope, "_TRACE_TABLE", trace_source)
        read_client = _sidecar_reader(ch_client)
        monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: read_client)

        result = read_eval_usage(
            organization_id=str(organization_id),
            workspace_id=str(workspace_id),
            project_ids=[],
            configured_project_ids=(),
            template_id=template_id,
            start_date=start,
            end_date=start + timedelta(microseconds=1),
            bucket_minutes=60,
            page=0,
            page_size=25,
        )

        assert result.total_runs == 2
        assert result.runs_period == 1
        assert sum(bucket.calls for bucket in result.chart) == 1
        assert [log.log_id for log in result.logs] == [str(at_start)]
    finally:
        if "read_client" in locals():
            read_client.close()
        ch_client.execute(f"DROP TABLE IF EXISTS {trace_source}")
        ch_client.execute(f"DROP TABLE IF EXISTS {usage_table}")


@pytest.mark.integration
def test_eval_usage_real_ch25_seeks_deep_pages_inside_one_second(
    ch_client, monkeypatch
):
    """A deep page splits [start, start + 1 s) at sub-second midpoints.

    With one row per leaf, a page past the first is found by halving the
    second, then halving the half it falls in. Page 2 is found only when each
    midpoint keeps its microseconds: truncated to ``start``, the first split
    reads every run as newer, and page 2 comes back empty.
    """

    suffix = uuid.uuid4().hex[:10]
    usage_table = f"_test_eval_usage_seek_{suffix}"
    trace_source = f"_test_eval_usage_seek_trace_{suffix}"
    organization_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    template_id = str(uuid.uuid4())
    start = datetime(2026, 8, 12, tzinfo=UTC)
    # Two runs on each side of the first midpoint, start + 500 ms.
    offsets_ms = (100, 200, 600, 800)
    log_ids = [uuid.uuid4() for _ in offsets_ms]

    def row(row_id, log_id, created_at):
        return (
            row_id,
            log_id,
            organization_id,
            workspace_id,
            template_id,
            "success",
            '{"output":{"output":"Passed"}}',
            "",
            0,
            created_at,
            created_at,
            0,
            1,
        )

    try:
        ch_client.execute(
            f"""
            CREATE TABLE {usage_table} (
                id Int64,
                log_id UUID,
                organization_id UUID,
                workspace_id Nullable(UUID),
                source_id String,
                status String,
                config String,
                eval_trace_id String,
                deleted UInt8,
                created_at DateTime64(6, 'UTC'),
                _peerdb_synced_at DateTime64(6, 'UTC'),
                _peerdb_is_deleted UInt8,
                _peerdb_version Int64
            ) ENGINE = MergeTree
            ORDER BY id
            """
        )
        ch_client.execute(
            f"""
            CREATE TABLE {trace_source} (
                id UUID,
                project_id UUID,
                is_deleted UInt8,
                _version UInt64
            ) ENGINE = ReplacingMergeTree(_version, is_deleted)
            ORDER BY (project_id, id)
            """
        )
        ch_client.execute(
            f"INSERT INTO {usage_table} VALUES",
            [
                row(index + 1, log_ids[index], start + timedelta(milliseconds=ms))
                for index, ms in enumerate(offsets_ms)
            ],
        )
        monkeypatch.setattr(eval_usage, "_USAGE_TABLE", usage_table)
        monkeypatch.setattr(trace_project_scope, "_TRACE_TABLE", trace_source)
        # One row per leaf keeps the fixture to four runs and never needs the
        # id seek.
        monkeypatch.setattr(eval_usage, "_MAX_PAGE_SELECTION_ROWS", 1)
        read_client = _sidecar_reader(ch_client)
        monkeypatch.setattr(eval_usage, "get_clickhouse_client", lambda: read_client)

        def page(number):
            result = read_eval_usage(
                organization_id=str(organization_id),
                workspace_id=str(workspace_id),
                project_ids=[],
                configured_project_ids=(),
                template_id=template_id,
                start_date=start,
                end_date=start + timedelta(seconds=1),
                bucket_minutes=60,
                page=number,
                page_size=1,
            )
            return [log.log_id for log in result.logs]

        newest_first = [[str(log_id)] for log_id in reversed(log_ids)]
        assert [page(number) for number in range(len(log_ids))] == newest_first
    finally:
        if "read_client" in locals():
            read_client.close()
        ch_client.execute(f"DROP TABLE IF EXISTS {trace_source}")
        ch_client.execute(f"DROP TABLE IF EXISTS {usage_table}")
