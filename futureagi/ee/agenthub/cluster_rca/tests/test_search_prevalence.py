"""Prevalence and count accuracy tests for cluster-RCA search() handlers (no DB).

Pins that every search entity returns exact total_count (never capped at page
size), matched_traces, and searched_traces (scoped after filter narrowing, not
unfiltered cluster size), and surfaces ClickHouse count-read outages as
ERROR_CODE_UNAVAILABLE instead of pairing hits with zero matches.
"""

from types import SimpleNamespace
from unittest.mock import patch

from ee.agenthub.cluster_rca.agent import ClusterAnalysisAgent
from ee.agenthub.cluster_rca.tools import ERROR_CODE_UNAVAILABLE


def _bare_agent() -> ClusterAnalysisAgent:
    agent = ClusterAnalysisAgent.__new__(ClusterAnalysisAgent)
    agent.project_id = "proj-1"
    agent.cluster_uuid = "cluster-uuid-1"
    agent.cluster_label = "S-CLUSTER1"
    agent.cluster_id = "S-CLUSTER1"
    agent._alias_to_uuid = {}
    agent._uuid_to_alias = {}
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

    def test_searched_traces_reflects_filtered_scope_not_full_cluster(self):
        agent = _bare_agent()
        agent._cluster_trace_uuids_cache["cluster-uuid-1"] = _trace_uuids(135)
        narrowed = _trace_uuids(40)
        agent._resolve_scoped_trace_uuids = lambda _f: (narrowed, None)

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.search_trace_ids",
                return_value=(["trace-000"], 12),
            ),
            patch("ee.agenthub.cluster_rca.agent.trace_roots", return_value={}),
        ):
            res = agent._search_traces(
                "429",
                {"cluster_id": "S-CLUSTER1", "attr.region": "us-east"},
                limit=20,
            )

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

    def test_count_read_outage_returns_unavailable_error(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(10), None)

        with patch(
            "ee.agenthub.cluster_rca.agent.search_trace_ids",
            return_value=(["trace-000"], None),
        ):
            res = agent._search_traces("429", {"cluster_id": "S-CLUSTER1"}, limit=20)

        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_UNAVAILABLE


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

    def test_unpatched_query_layer_surfaces_empty_count_read_as_unavailable(self):
        """Patches only _execute_read so the query layer's [] -> None mapping
        and the agent's error handling are verified together."""
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(135), None)
        span_row = (
            "sp-1",
            "trace-000",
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

        with (
            patch(
                "tracer.services.clickhouse.cluster_rca_spans._execute_read",
                side_effect=[[span_row], []],
            ),
            patch(
                "tracer.services.clickhouse.v2.trajectory_hydration."
                "is_trajectory_store_read_enabled",
                return_value=False,
            ),
        ):
            res = agent._search_spans(
                "RateLimitReached", {"cluster_id": "S-CLUSTER1"}, limit=20
            )

        assert res["is_error"] is True
        assert res["code"] == ERROR_CODE_UNAVAILABLE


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

    def test_count_read_outage_returns_unavailable_error(self):
        agent = _bare_agent()
        agent._resolve_scoped_trace_uuids = lambda _f: (_trace_uuids(10), None)

        with patch(
            "ee.agenthub.cluster_rca.agent.search_sessions_in_traces",
            return_value=(["sess-1"], None),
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
            for i in range(3)
        ]

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.selectors.search_cluster_scan_issues",
                return_value=issues,
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.selectors.count_matching_scan_issues",
                return_value=(35, 26),
            ) as mock_count,
        ):
            res = agent._search_scan_issues(
                "RateLimitReached", {"cluster_id": "S-CLUSTER1"}, limit=2
            )

        mock_count.assert_called_once_with(
            "cluster-uuid-1",
            scoped,
            "RateLimitReached",
        )
        assert len(res["items"]) == 2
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
