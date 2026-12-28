"""Prevalence and count accuracy tests for cluster-RCA search() handlers (no DB).

Pins that every search entity returns exact total_count (never capped at page
size), matched_traces, and searched_traces (scoped after filter narrowing, not
unfiltered cluster size); keeps the fetched page with null count fields when
only a capped ClickHouse count read fails; and returns ERROR_CODE_UNAVAILABLE
whenever a ClickHouse page read fails.
"""

import threading
from types import SimpleNamespace
from unittest.mock import patch

from ee.agenthub.cluster_rca.agent import ClusterAnalysisAgent
from ee.agenthub.cluster_rca.tools import ERROR_CODE_UNAVAILABLE
from tracer.services.clickhouse.cluster_rca_spans import (
    _AGENT_SPAN_KEYS,
    _SEARCH_COUNT_EXECUTION_CAP_MS,
    ClusterReadUnavailable,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    pinned_read_state,
)


def _bare_agent() -> ClusterAnalysisAgent:
    agent = ClusterAnalysisAgent.__new__(ClusterAnalysisAgent)
    agent.project_id = "proj-1"
    agent.cluster_uuid = "cluster-uuid-1"
    agent.cluster_label = "S-CLUSTER1"
    agent.cluster_id = "S-CLUSTER1"
    agent._alias_to_uuid = {}
    agent._uuid_to_alias = {}
    agent._alias_counters = {}
    agent._counter_lock = threading.Lock()
    agent._cluster_session_uuids_cache = {}
    agent._cluster_trace_uuids_cache = {}
    agent.findings = []
    agent.synthesis = None
    agent._investigation_complete = False
    agent._synthesis_is_last_resort = False
    agent.on_event = lambda *a, **k: None
    return agent


def _trace_uuids(count: int) -> list[str]:
    return [f"trace-{i:03d}" for i in range(count)]


def _raw_span_row(span_id: str, trace_id: str) -> tuple:
    return (
        span_id,
        trace_id,
        "",
        "llm",
        "llm",
        "chat",
        "ERROR",
        "RateLimitReached",
        100,
        "2026-06-22 01:02:03",
        "2026-06-22 01:02:04",
        "req",
        "RateLimitReached",
        "gpt",
        "openai",
        10,
        20,
        30,
        0.001,
        "[]",
        "trace",
        "sess-1",
    )


def _ch_result(columns: list[str], rows: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(columns=columns, data=rows)


class TestSearchTracesPrevalence:
    def test_reports_exact_total_and_trace_prevalence_beyond_page_size(self):
        agent = _bare_agent()
        scoped = _trace_uuids(135)
        agent._resolve_scoped_trace_uuids = lambda _f: (scoped, None)

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.search_trace_ids",
                return_value=(["trace-000", "trace-001"], 26),
            ) as mock_search,
            patch(
                "ee.agenthub.cluster_rca.agent.trace_roots",
                return_value={
                    "trace-000": {"input": "req 429", "output": ""},
                    "trace-001": {"input": "", "output": "err 429"},
                },
            ),
        ):
            res = agent._search_traces("429", {"cluster_id": "S-CLUSTER1"}, limit=2)

        mock_search.assert_called_once_with("proj-1", scoped, "429", limit=2)
        assert len(res["items"]) == 2
        assert res["items"][0]["trace_id"] == "T01"
        assert res["total_count"] == 26
        assert res["matched_traces"] == 26
        assert res["searched_traces"] == 135
        assert res["has_more"] is True

    def test_exact_page_boundary_sets_has_more_false(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(135), None)

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.search_trace_ids",
                return_value=(["trace-000", "trace-001"], 2),
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.trace_roots",
                return_value={},
            ),
        ):
            res = agent._search_traces("429", {"cluster_id": "S-CLUSTER1"}, limit=2)

        assert res["total_count"] == 2
        assert res["matched_traces"] == 2
        assert res["searched_traces"] == 135
        assert res["has_more"] is False

    def test_a_failed_snippet_read_keeps_the_matches_and_their_count(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(135), None)

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.search_trace_ids",
                return_value=(["trace-000", "trace-001"], 26),
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.trace_roots",
                side_effect=ClusterReadUnavailable(),
            ),
        ):
            res = agent._search_traces("429", {"cluster_id": "S-CLUSTER1"}, limit=2)

        assert res["matched_traces"] == 26
        assert [item["snippet"] for item in res["items"]] == ["", ""]

    def test_searched_traces_reflects_filtered_scope_not_full_cluster(self):
        agent = _bare_agent()
        all_traces = _trace_uuids(135)
        narrowed = _trace_uuids(40)
        agent._cluster_trace_uuids_cache["cluster-uuid-1"] = all_traces

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.scoped_trace_ids",
                return_value=narrowed,
            ) as mock_scoped,
            patch(
                "ee.agenthub.cluster_rca.agent.search_trace_ids",
                return_value=(["trace-000"], 12),
            ) as mock_search,
            patch("ee.agenthub.cluster_rca.agent.trace_roots", return_value={}),
        ):
            res = agent._search_traces(
                "429",
                {"cluster_id": "S-CLUSTER1", "attr.region": "us-east"},
                limit=20,
            )

        mock_scoped.assert_called_once()
        scoped_pid, scoped_blast, canonical = mock_scoped.call_args.args
        assert scoped_pid == "proj-1"
        assert scoped_blast == all_traces
        assert canonical[0]["column_id"] == "region"
        assert canonical[0]["filter_config"]["col_type"] == "SPAN_ATTRIBUTE"
        assert canonical[0]["filter_config"]["filter_value"] == "us-east"
        mock_search.assert_called_once_with("proj-1", narrowed, "429", limit=20)
        assert res["searched_traces"] == 40
        assert res["matched_traces"] == 12
        assert "cluster_traces" not in res

    def test_empty_scope_returns_zero_prevalence_fields(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: ([], None)

        res = agent._search_traces("429", {"cluster_id": "S-CLUSTER1"}, limit=20)
        assert res == {
            "items": [],
            "total_count": 0,
            "matched_traces": 0,
            "searched_traces": 0,
            "has_more": False,
        }

    def test_count_read_failure_keeps_page_with_null_counts(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(10), None)
        calls: list[dict] = []

        def _fake_read(sql: str, params: dict, **kwargs) -> list:
            calls.append({"sql": sql, "kwargs": dict(kwargs)})
            if "uniqExact(" in sql:
                return []
            return [("trace-000",)]

        with (
            patch(
                "tracer.services.clickhouse.cluster_rca_spans._execute_read",
                side_effect=_fake_read,
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.trace_roots",
                return_value={"trace-000": {"input": "req 429", "output": ""}},
            ),
        ):
            res = agent._search_traces("429", {"cluster_id": "S-CLUSTER1"}, limit=20)

        assert "is_error" not in res
        assert len(res["items"]) == 1
        assert res["items"][0]["trace_id"] == "T01"
        assert res["total_count"] is None
        assert res["matched_traces"] is None
        assert res["has_more"] is None
        assert res["searched_traces"] == 10
        cap = calls[1]["kwargs"].get("server_execution_cap_ms")
        assert cap == _SEARCH_COUNT_EXECUTION_CAP_MS

    def test_failed_page_read_with_successful_count_returns_unavailable(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(10), None)

        with patch(
            "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
            side_effect=[
                RuntimeError("page read failed"),
                _ch_result(["t"], [{"t": 5}]),
            ],
        ):
            res = agent._search_traces("429", {"cluster_id": "S-CLUSTER1"}, limit=20)

        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_UNAVAILABLE

    def test_legitimate_zero_match_returns_zero_counts_not_error(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(10), None)

        with patch(
            "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
            side_effect=[
                _ch_result(["trace_id"], []),
                _ch_result(["t"], [{"t": 0}]),
            ],
        ):
            res = agent._search_traces("absent", {"cluster_id": "S-CLUSTER1"}, limit=20)

        assert res == {
            "items": [],
            "total_count": 0,
            "matched_traces": 0,
            "searched_traces": 10,
            "has_more": False,
        }


class TestSearchSpansPrevalence:
    def test_reports_total_spans_and_distinct_matched_traces(self):
        agent = _bare_agent()
        scoped = _trace_uuids(135)
        agent._resolve_scoped_trace_uuids = lambda _f: (scoped, None)
        page_rows = [
            {
                "span_id": "sp-1",
                "trace_id": "trace-000",
                "name": "llm",
                "observation_type": "llm",
                "input": "",
                "output": "RateLimitReached",
                "status_message": "429",
            },
            {
                "span_id": "sp-2",
                "trace_id": "trace-000",
                "name": "llm",
                "observation_type": "llm",
                "input": "",
                "output": "RateLimitReached",
                "status_message": "429",
            },
        ]

        with patch(
            "ee.agenthub.cluster_rca.agent.search_spans_in_traces",
            return_value=(page_rows, (47, 20)),
        ) as mock_search:
            res = agent._search_spans(
                "RateLimitReached", {"cluster_id": "S-CLUSTER1"}, limit=2
            )

        mock_search.assert_called_once_with(
            "proj-1", scoped, "RateLimitReached", limit=2
        )
        assert len(res["items"]) == 2
        assert res["items"][0]["span"] == "Sp01"
        assert res["total_count"] == 47
        assert res["matched_traces"] == 20
        assert res["searched_traces"] == 135
        assert res["has_more"] is True

    def test_empty_scope_returns_zero_prevalence_fields(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: ([], None)

        res = agent._search_spans("429", {"cluster_id": "S-CLUSTER1"}, limit=20)
        assert res == {
            "items": [],
            "total_count": 0,
            "matched_traces": 0,
            "searched_traces": 0,
            "has_more": False,
        }

    def test_unpatched_query_layer_keeps_page_with_null_counts_on_count_failure(self):
        """Patches only _execute_read so count failure keeps page + null counts."""
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(135), None)
        calls: list[dict] = []

        def _fake_read(sql: str, params: dict, **kwargs) -> list:
            calls.append({"sql": sql, "kwargs": dict(kwargs)})
            if "uniqExact(" in sql:
                return []
            return [_raw_span_row("sp-1", "trace-000")]

        with (
            patch(
                "tracer.services.clickhouse.cluster_rca_spans._execute_read",
                side_effect=_fake_read,
            ),
            pinned_read_state(TrajectoryReadState.NOT_READY),
        ):
            res = agent._search_spans(
                "RateLimitReached", {"cluster_id": "S-CLUSTER1"}, limit=20
            )

        assert "is_error" not in res
        assert len(res["items"]) == 1
        assert res["items"][0]["span"] == "Sp01"
        assert res["total_count"] is None
        assert res["matched_traces"] is None
        assert res["has_more"] is None
        assert res["searched_traces"] == 135
        cap = calls[1]["kwargs"].get("server_execution_cap_ms")
        assert cap == _SEARCH_COUNT_EXECUTION_CAP_MS

    def test_failed_page_read_with_successful_count_returns_unavailable(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(135), None)

        with (
            patch(
                "tracer.services.clickhouse.cluster_rca_spans._analytics."
                "execute_ch_query",
                side_effect=[
                    RuntimeError("page read failed"),
                    _ch_result(["s", "t"], [{"s": 47, "t": 20}]),
                ],
            ),
            pinned_read_state(TrajectoryReadState.NOT_READY),
        ):
            res = agent._search_spans(
                "RateLimitReached", {"cluster_id": "S-CLUSTER1"}, limit=20
            )

        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_UNAVAILABLE

    def test_legitimate_zero_match_returns_zero_counts_not_error(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(135), None)

        with (
            patch(
                "tracer.services.clickhouse.cluster_rca_spans._analytics."
                "execute_ch_query",
                side_effect=[
                    _ch_result(list(_AGENT_SPAN_KEYS), []),
                    _ch_result(["s", "t"], [{"s": 0, "t": 0}]),
                ],
            ),
            pinned_read_state(TrajectoryReadState.NOT_READY),
        ):
            res = agent._search_spans("absent", {"cluster_id": "S-CLUSTER1"}, limit=20)

        assert res == {
            "items": [],
            "total_count": 0,
            "matched_traces": 0,
            "searched_traces": 135,
            "has_more": False,
        }


class TestSearchSessionsPrevalence:
    def test_reports_total_sessions_and_matched_traces(self):
        agent = _bare_agent()
        scoped = _trace_uuids(135)
        agent._resolve_scoped_trace_uuids = lambda _f: (scoped, None)

        with patch(
            "ee.agenthub.cluster_rca.agent.search_sessions_in_traces",
            return_value=(["sess-1", "sess-2"], (12, 45)),
        ) as mock_search:
            res = agent._search_sessions("429", {"cluster_id": "S-CLUSTER1"}, limit=2)

        mock_search.assert_called_once_with("proj-1", scoped, "429", limit=2)
        assert len(res["items"]) == 2
        assert res["items"][0]["session_id"] == "Sess01"
        assert res["total_count"] == 12
        assert res["matched_traces"] == 45
        assert res["searched_traces"] == 135
        assert res["has_more"] is True

    def test_empty_scope_returns_zero_prevalence_fields(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: ([], None)

        res = agent._search_sessions("429", {"cluster_id": "S-CLUSTER1"}, limit=20)
        assert res == {
            "items": [],
            "total_count": 0,
            "matched_traces": 0,
            "searched_traces": 0,
            "has_more": False,
        }

    def test_count_read_failure_keeps_page_with_null_counts(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(10), None)
        calls: list[dict] = []

        def _fake_read(sql: str, params: dict, **kwargs) -> list:
            calls.append({"sql": sql, "kwargs": dict(kwargs)})
            if "uniqExact(" in sql:
                return []
            return [("sess-1",)]

        with patch(
            "tracer.services.clickhouse.cluster_rca_spans._execute_read",
            side_effect=_fake_read,
        ):
            res = agent._search_sessions("429", {"cluster_id": "S-CLUSTER1"}, limit=20)

        assert "is_error" not in res
        assert len(res["items"]) == 1
        assert res["items"][0]["session_id"] == "Sess01"
        assert res["total_count"] is None
        assert res["matched_traces"] is None
        assert res["has_more"] is None
        assert res["searched_traces"] == 10
        cap = calls[1]["kwargs"].get("server_execution_cap_ms")
        assert cap == _SEARCH_COUNT_EXECUTION_CAP_MS

    def test_failed_page_read_with_successful_count_returns_unavailable(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(10), None)

        with patch(
            "tracer.services.clickhouse.cluster_rca_spans._analytics.execute_ch_query",
            side_effect=[
                RuntimeError("page read failed"),
                _ch_result(["s", "t"], [{"s": 3, "t": 5}]),
            ],
        ):
            res = agent._search_sessions("429", {"cluster_id": "S-CLUSTER1"}, limit=20)

        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_UNAVAILABLE


class TestSearchScanIssuesPrevalence:
    def test_reports_total_issues_and_matched_traces(self):
        agent = _bare_agent()
        scoped = _trace_uuids(135)
        agent._resolve_scoped_trace_uuids = lambda _f: (scoped, None)
        issues = [
            SimpleNamespace(
                id=f"issue-{i}",
                scan_result=SimpleNamespace(trace_id=f"trace-00{i}"),
                category="rate_limit",
                group="Provider",
                fix_layer="Infra",
                brief="RateLimitReached 429",
            )
            for i in range(2)
        ]

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.selectors.search_cluster_scan_issues",
                return_value=issues,
            ) as mock_search,
            patch(
                "ee.agenthub.cluster_rca.agent.selectors.count_matching_scan_issues",
                return_value=(35, 26),
            ) as mock_count,
        ):
            res = agent._search_scan_issues(
                "RateLimitReached", {"cluster_id": "S-CLUSTER1"}, limit=2
            )

        mock_search.assert_called_once_with(
            "cluster-uuid-1",
            scoped,
            "RateLimitReached",
            2,
        )
        mock_count.assert_called_once_with(
            "cluster-uuid-1",
            scoped,
            "RateLimitReached",
        )
        assert len(res["items"]) == 2
        assert res["items"][0]["id"] == "I01"
        assert res["total_count"] == 35
        assert res["matched_traces"] == 26
        assert res["searched_traces"] == 135
        assert res["has_more"] is True

    def test_empty_scope_returns_zero_prevalence_fields(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: ([], None)

        res = agent._search_scan_issues("429", {"cluster_id": "S-CLUSTER1"}, limit=20)
        assert res == {
            "items": [],
            "total_count": 0,
            "matched_traces": 0,
            "searched_traces": 0,
            "has_more": False,
        }


class TestSearchPredicateConsistency:
    def test_status_message_only_match_agrees_between_spans_and_traces(self):
        agent = _bare_agent()
        scoped = _trace_uuids(5)
        agent._resolve_scoped_trace_uuids = lambda _f: (scoped, None)
        span = {
            "input": "ok",
            "output": "ok",
            "name": "tool",
            "status_message": "UpstreamQuotaExhausted",
        }

        def _eval_sql(sql: str, params: dict, **kwargs) -> list:
            q = params["q"].lower()
            # The predicate, not the projection (the span page names the column).
            checks_status = "positionCaseInsensitive(status_message" in sql
            matched = (
                q in span["input"].lower()
                or q in span["output"].lower()
                or q in span["name"].lower()
                or (checks_status and q in span["status_message"].lower())
            )
            if "uniqExact(id), uniqExact(trace_id)" in sql:
                return [(1, 1)] if matched else [(0, 0)]
            if "uniqExact(trace_id)" in sql:
                return [(1,)] if matched else [(0,)]
            if "SELECT DISTINCT toString(trace_id)" in sql:
                return [("trace-000",)] if matched else []
            return [_raw_span_row("sp-1", "trace-000")] if matched else []

        with (
            patch(
                "tracer.services.clickhouse.cluster_rca_spans._execute_read",
                side_effect=_eval_sql,
            ),
            patch("ee.agenthub.cluster_rca.agent.trace_roots", return_value={}),
            pinned_read_state(TrajectoryReadState.NOT_READY),
        ):
            spans_res = agent._search_spans(
                "UpstreamQuotaExhausted", {"cluster_id": "S-CLUSTER1"}, limit=20
            )
            traces_res = agent._search_traces(
                "UpstreamQuotaExhausted", {"cluster_id": "S-CLUSTER1"}, limit=20
            )

        assert spans_res["matched_traces"] == 1
        assert traces_res["matched_traces"] == 1
        assert spans_res["matched_traces"] == traces_res["matched_traces"]
