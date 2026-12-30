"""
Tests for TraceListQueryBuilder enhancements — Phase 1C/1D.

Unit tests on the query builder (SQL generation + params),
not e2e API tests — the CH infrastructure is already tested elsewhere.
"""

import uuid

import pytest

from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilder


@pytest.fixture
def project_id():
    return str(uuid.uuid4())


class TestSearch:

    def test_search_none_omits_filter(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build()
        assert "ILIKE" not in query
        assert "search" not in params

    def test_search_empty_string_omits_filter(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, search="")
        query, params = builder.build()
        assert "ILIKE" not in query

    def test_search_count_does_not_use_legacy_scan(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            search="test",
        )
        with pytest.raises(ValueError, match="bounded_search_required"):
            builder.build_count_query()


class TestConfigurableColumns:


    def test_trace_id_always_included(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            columns=["cost"],
        )
        query, _ = builder.build()
        assert "trace_id" in query

    def test_unknown_columns_ignored(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            columns=["status", "nonexistent_column"],
        )
        query, _ = builder.build()
        assert "status" in query
        assert "nonexistent_column" not in query


class TestExistingBehaviorPreserved:
    """Ensure existing functionality isn't broken."""


    def test_custom_sort_remains_unsupported(self, project_id):
        builder = TraceListQueryBuilder(
            project_id=project_id,
            sort_params=[{"column_id": "latency", "direction": "desc"}],
        )
        with pytest.raises(ValueError, match="unsupported_filter_modifiers"):
            builder.build()


    def test_eval_query_empty_when_no_config_ids(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id)
        query, params = builder.build_eval_query(["t1", "t2"])
        assert query == ""

    def test_eval_query_empty_when_no_trace_ids(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, eval_config_ids=["ec1"])
        query, params = builder.build_eval_query([])
        assert query == ""

    def test_eval_query_built_when_both_provided(self, project_id):
        builder = TraceListQueryBuilder(project_id=project_id, eval_config_ids=["ec1"])
        query, params = builder.build_eval_query(["t1"])
        assert "tracer_eval_logger" in query
        assert params["trace_ids"] == ("t1",)
        assert params["eval_config_ids"] == ("ec1",)


class TestPerfQueryShapes:
    """Pin the OOM fixes: bounded top-N pagination, page-scoped eval dedup,
    and time-bounded trace-membership filter subqueries.

    Each shape below was measured against a 10M-span / 2M-trace / 10M-eval
    stress dataset; the pinned form is the one that stays within tens-to-
    hundreds of MiB instead of OOM-crashing the ClickHouse server.
    """


    @pytest.mark.parametrize("fractional", [False, True], ids=["whole", "subsecond"])
    def test_membership_filter_subqueries_are_time_bounded(
        self, project_id, fractional
    ):
        """Trace-membership wraps (`trace_id IN (SELECT … FROM spans …)`) for
        system-metric/attr filters must carry the window's created_at lower
        bound — without it every filtered request scanned the project's entire
        span history. A whole-second bound keeps its historical text; a
        sub-second bound renders exactly via epoch microseconds."""
        from datetime import UTC, datetime, timedelta

        start = datetime(2026, 10, 20, 12, tzinfo=UTC)
        if fractional:
            start += timedelta(microseconds=500_001)
        end = start + timedelta(hours=1)
        builder = TraceListQueryBuilder(
            project_id=project_id,
            filters=[
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": [start.isoformat(), end.isoformat()],
                    },
                },
                {
                    "column_id": "model",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4o",
                    },
                },
            ],
        )
        query, params = builder.build()
        sub = query.split("trace_id IN (")[1]
        historical = "created_at >= %(start_date)s - INTERVAL 1 DAY"
        exact = (
            "created_at >= fromUnixTimestamp64Micro(%(start_date_exact_us)s, 'UTC')"
            " - INTERVAL 1 DAY"
        )
        if fractional:
            assert exact in sub and historical not in sub
            epoch = datetime(1970, 1, 1, tzinfo=UTC)
            assert params["start_date_exact_us"] == (start - epoch) // timedelta(
                microseconds=1
            )
        else:
            assert historical in sub and exact not in sub
            assert "start_date_exact_us" not in params


class TestUsageSortedSingleQuery:
    """Usage-sorted trace reads compute page rows and exact total in one scan."""


    def test_list_traces_of_session_usage_sort_timeout_returns_503(self, project_id):
        import inspect
        from types import SimpleNamespace
        from unittest import mock

        from tracer.services.read_deadlines import ReadDeadlineExceeded
        from tracer.views.trace import TraceView

        view = TraceView.__new__(TraceView)
        view._gm = SimpleNamespace(
            success_response=lambda payload: ("ok", payload),
            bad_request=lambda msg: ("bad_request", msg),
            custom_error_response=lambda status_code, message, **kwargs: (
                status_code,
                message,
                kwargs,
            ),
        )
        org = SimpleNamespace(id="org-a")
        request = SimpleNamespace(
            organization=org,
            user=SimpleNamespace(organization=org),
            query_params={},
            validated_query_data={
                "project_id": project_id,
                "filters": [],
                "sort_params": [{"column_id": "cost", "direction": "desc"}],
                "page_number": 0,
                "page_size": 10,
            },
        )
        analytics = mock.MagicMock()
        analytics.run.side_effect = ReadDeadlineExceeded(
            "usage sort timed out"
        )
        project = SimpleNamespace(id=project_id, trace_type="observe")
        project_qs = mock.MagicMock()
        project_qs.filter.return_value.first.return_value = project

        with (
            mock.patch("tracer.views.trace.apply_topic_filter", return_value=None),
            mock.patch(
                "tracer.views.trace._project_queryset_for_request",
                return_value=project_qs,
            ),
            mock.patch("tracer.views.trace.CustomEvalConfig") as eval_config,
            mock.patch(
                "tracer.views.trace.get_annotation_labels_for_project",
                return_value=[],
            ),
            mock.patch(
                "tracer.views.trace.TraceViewQueryService",
                return_value=analytics,
            ),
            mock.patch("tracer.views.trace.logger") as mock_logger,
        ):
            eval_config.objects.filter.return_value.select_related.return_value = []
            status_code, _message, extra = inspect.unwrap(
                TraceView.list_traces_of_session
            )(view, request)

        analytics.run.assert_called_once()
        assert status_code == 503
        assert extra["code"] == "service_unavailable"
        warning_events = [
            call.args[0] for call in mock_logger.warning.call_args_list if call.args
        ]
        exception_events = [
            call.args[0] for call in mock_logger.exception.call_args_list if call.args
        ]
        assert "observe_trace_list_query_unavailable" in warning_events
        assert "observe_trace_list_request_failed" not in exception_events


_SESSION = uuid.UUID("5b0e6a5e-6f0a-5c1e-9d0c-3a7b6f2f7e11")


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"trace_session_id": _SESSION}, str(_SESSION)),
        ({"trace_session_id": str(_SESSION)}, str(_SESSION)),
        ({"trace_session_id": "00000000-0000-0000-0000-000000000000"}, None),
        ({"trace_session_id": ""}, None),
        ({"trace_session_id": None}, None),
        ({}, None),
    ],
    ids=["uuid", "uuid-string", "nil-uuid", "empty", "none", "missing"],
)
def test_trace_row_session_id(row, expected):
    from tracer.views.trace import _trace_row_session_id

    assert _trace_row_session_id(row) == expected
