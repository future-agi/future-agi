"""SQL-string checks: the ClickHouse eval readers of AnalyticsQueryService and
the v2 trace detail route late-span evals through the eval-quality projection.
No database, no ClickHouse."""

import pytest
from django.test import override_settings

from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.utils.late_span import SKIP_REASON


class _Result:
    def __init__(self, data):
        self.data = data


def _svc(cls=AnalyticsQueryService, rows=()):
    svc = cls()
    captured = {"calls": []}

    def _recorder(query, params=None, timeout_ms=None, settings=None):
        captured["calls"].append((query, params))
        captured["query"] = query
        captured["params"] = params
        return _Result(list(rows))

    svc.execute_ch_query = _recorder
    return svc, captured


def _assert_routed(query, params, *, project=True):
    assert "late_span.is_deleted = 0" in query
    assert "FROM spans FINAL" in query
    assert "(toString(trace_id), id) IN (SELECT toString(window_scan.trace_id)" in query
    assert "window_scan.target_type = 'span'" in query
    assert "%(late_skip_reason)s" in query
    assert params["late_skip_reason"] == SKIP_REASON
    if project:
        assert "project_id = toUUID(%(project_id)s)" in query
    else:
        assert "toUUID(%(project_id)s)" not in query


@pytest.mark.unit
class TestChildrenEvalMetrics:
    def test_routed_and_scoped(self):
        svc, cap = _svc()
        svc.get_children_eval_metrics_ch(["s1"], project_id="p1")
        q, p = cap["query"], cap["params"]
        _assert_routed(q, p)
        assert "AND NOT ifNull((latest_eval.target_type = 'span'" in q
        assert "window_scan.observation_span_id IN %(span_ids)s" in q
        assert p["span_ids"] == ["s1"] and p["project_id"] == "p1"

    def test_without_project_fails_before_any_read(self):
        # No unscoped spans scan: the caller's project scope is required.
        svc, cap = _svc()
        with pytest.raises(ValueError, match="project scope"):
            svc.get_children_eval_metrics_ch(["s1"])
        assert cap["calls"] == []

    @override_settings(CH25_EVAL_LOGGER_TABLE="tracer_eval_logger_v2")
    def test_v2_table_keeps_safe_lifecycle(self):
        svc, cap = _svc(V2AnalyticsQueryService)
        svc.get_children_eval_metrics_ch(["s1"], project_id="p1")
        q = cap["query"]
        assert "'completed' AS status" in q
        assert "FROM tracer_eval_logger_v2 AS window_scan" in q
        _assert_routed(q, cap["params"])


@pytest.mark.unit
class TestEvalDetail:
    def test_routed_scoped_and_bound_to_the_row(self):
        svc, cap = _svc(rows=[{"trace_id": "t1"}])
        svc.get_eval_detail_ch("sp", "cfg", project_id="p1")
        q, p = cap["calls"][-1]
        _assert_routed(q, p)
        assert "AND NOT ifNull((latest_eval.target_type = 'span'" in q
        assert "window_scan.custom_eval_config_id = %(config_id)s" in q
        assert "window_scan.trace_id = toUUID(%(trace_id)s)" in q
        assert p["project_id"] == "p1"
        assert p["span_id"] == "sp" and p["config_id"] == "cfg"
        assert p["trace_id"] == "t1"


@pytest.mark.unit
class TestTraceEvalScores:
    def test_aggregates_exclude_and_count_not_assessed(self):
        svc, cap = _svc()
        svc.get_trace_eval_scores_ch(["t1"], ["c1"], project_id="p1")
        q, p = cap["query"], cap["params"]
        _assert_routed(q, p)
        assert "AS nk_not_assessed" in q
        assert "countIf(nk_not_assessed) AS not_assessed_count" in q
        for agg in (
            "float_score",
            "bool_score",
            "float_count",
            "bool_count",
            "error_count",
            "skipped_count",
            "running_count",
            "pending_count",
        ):
            assert "NOT nk_not_assessed" in q.split(f"AS {agg}")[0][-400:], agg
        assert "window_scan.trace_id IN %(trace_ids)s" in q
        assert "window_scan.custom_eval_config_id IN %(config_ids)s" in q
        assert p["trace_ids"] == ["t1"] and p["config_ids"] == ["c1"]

    def test_without_project_fails_before_any_read(self):
        svc, cap = _svc()
        with pytest.raises(ValueError, match="project scope"):
            svc.get_trace_eval_scores_ch(["t1"], ["c1"])
        assert cap["calls"] == []

    def test_the_session_view_passes_its_project(self):
        import inspect

        from tracer.views import trace_session

        src = inspect.getsource(trace_session)
        # The arguments up to the deadline (str(project_id) holds its own parenthesis).
        call = src.split("analytics.get_trace_eval_scores_ch(", 1)[1].split(
            "timeout_ms", 1
        )[0]
        assert "project_id=str(project_id)" in call
        assert "not_assessed_marker(not_assessed)" in src

    @override_settings(CH25_EVAL_LOGGER_TABLE="tracer_eval_logger_v2")
    def test_v2_wrapper_passes_project(self):
        svc, cap = _svc(V2AnalyticsQueryService)
        svc.get_trace_eval_scores_ch(["t1"], ["c1"], project_id="p1")
        assert cap["params"]["project_id"] == "p1"
        _assert_routed(cap["query"], cap["params"])


@pytest.mark.unit
class TestTraceDetailRowFlag:
    def test_module_uses_projection(self):
        import inspect

        from tracer.services.clickhouse.v2.query_builders import trace_detail

        src = inspect.getsource(trace_detail)
        assert "from tracer.services.eval_quality import is_not_assessed" in src
        assert '"not_assessed": not_assessed' in src
        assert "drop_derived = is_errored or is_non_terminal or not_assessed" in src
