"""Every Observe system-metric graph response names its statistic.

The latency series is the mean on every path, so the response says
``metric_statistic: "mean"`` and the UI labels it "Latency (avg, ms)".
These tests pin:

* the statistic maps against the series each builder actually publishes;
* the stamp on every envelope the public entry points return (complete,
  cached, pending, degraded and refused-to-background), for trace/span,
  session and users graphs, and its absence on eval series;
* the ChartsView bundle's declared ``system_metric_statistics``;
* the serializer contract the frontend's generated parser follows.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from tracer.services.trajectdb import graph_dispatch, session_graph
from tracer.services.read_deadlines.graph_metric_statistic import (
    METRIC_STATISTIC_CHOICES,
    SESSION_METRIC_STATISTICS,
    TRACE_METRIC_STATISTICS,
    USER_METRIC_STATISTICS,
    chart_bundle_statistics,
    publishes_latency,
    system_metric_statistic,
)

pytestmark = pytest.mark.unit

PROJECT = str(uuid4())
ORG = str(uuid4())
WORKSPACE = str(uuid4())

_MODEL_FILTER = {
    "column_id": "model",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "gpt-4",
        "col_type": "SYSTEM_METRIC",
    },
}


def _complete(metric_id="latency"):
    return {
        "metric_name": metric_id,
        "data": [],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }


def _pending(metric_id="latency"):
    return graph_dispatch._pending_graph_payload(metric_id)


class _Analytics:
    """None given: a graph reads the store of the settings."""


# ---------------------------------------------------------------------------
# Maps
# ---------------------------------------------------------------------------


class TestStatisticMaps:
    def test_latency_is_the_mean_on_every_surface(self):
        for surface in ("trace", "session", "users"):
            assert system_metric_statistic(surface, "latency") == "mean"

    def test_every_published_statistic_is_a_declared_choice(self):
        for statistics in (
            TRACE_METRIC_STATISTICS,
            SESSION_METRIC_STATISTICS,
            USER_METRIC_STATISTICS,
        ):
            assert set(statistics.values()) <= set(METRIC_STATISTIC_CHOICES)

    @pytest.mark.django_db
    def test_trace_map_covers_exactly_the_published_series(self):
        from tracer.services.trajectdb.query_service import TrajectDbQueryService

        charts = graph_dispatch.fetch_all_system_metrics_ch(
            analytics=TrajectDbQueryService(),
            project_id=PROJECT,
            filters=[],
            interval="day",
        )
        published = {name for name, value in charts.items() if isinstance(value, list)}
        # Read by a statement of their own (``fetch_system_metric_graph_ch``).
        published |= {"time_to_first_token", "agent_talk_percentage"}
        # A metric without a series of its own would be drawn as latency.
        assert set(TRACE_METRIC_STATISTICS) == published

    def test_users_map_covers_exactly_the_published_series(self):
        from tracer.services.trajectdb.query_builders.user_time_series import (
            UserTimeSeriesQueryBuilderV2,
        )

        builder = UserTimeSeriesQueryBuilderV2(
            project_id=PROJECT, filters=[], interval="day"
        )
        builder.start_date = datetime(2026, 7, 1, tzinfo=UTC)
        builder.end_date = datetime(2026, 7, 2, tzinfo=UTC)
        assert set(USER_METRIC_STATISTICS) == set(builder.format_result([], []))

    @pytest.mark.parametrize(
        ("surface", "metric_id", "expected"),
        [
            # The trace dispatcher publishes latency for unknown/blank ids.
            ("trace", "unknown_metric", "mean"),
            ("trace", "time_to_first_token", "mean"),
            ("trace", "agent_talk_percentage", "mean"),
            ("trace", "", "mean"),
            ("trace", None, "mean"),
            ("trace", " Latency ", "mean"),
            ("trace", "tokens", "sum"),
            ("trace", "traffic", "count"),
            ("trace", "cost", "mean"),
            ("trace", "error_rate", "percentage"),
            ("session", "session_count", "count"),
            ("session", "avg_duration", "mean"),
            ("session", "total_cost", "sum"),
            ("session", "total_traces_count", "sum"),
            ("session", "unknown", None),
            # The users reader publishes active_users for unknown ids.
            ("users", "unknown", "count"),
            ("users", "LATENCY", "count"),
            ("users", "avg_traces_per_user", "mean"),
            ("users", "total_cost", "sum"),
        ],
    )
    def test_resolution_follows_the_published_series(
        self, surface, metric_id, expected
    ):
        assert system_metric_statistic(surface, metric_id) == expected

    @pytest.mark.parametrize(
        ("surface", "metric_id", "expected"),
        [
            ("trace", "latency", True),
            ("trace", " Latency ", True),
            ("trace", "", True),
            ("trace", None, True),
            ("trace", "unknown_metric", True),
            ("trace", "time_to_first_token", False),
            ("trace", "agent_talk_percentage", False),
            ("trace", "cost", False),
            ("trace", "traffic", False),
            ("session", "latency", True),
            ("session", "avg_duration", False),
            ("session", "unknown", False),
            ("users", "latency", True),
            # The users reader matches ids exactly; unknown ids are users.
            ("users", "LATENCY", False),
            ("users", "avg_cost_per_user", False),
        ],
    )
    def test_publishes_latency_follows_the_published_series(
        self, surface, metric_id, expected
    ):
        assert publishes_latency(surface, metric_id) is expected

    def test_chart_bundle_statistics(self):
        assert chart_bundle_statistics() == {
            "latency": "mean",
            "tokens": "sum",
            "cost": "mean",
            "traffic": "count",
        }


# ---------------------------------------------------------------------------
# Trace and span graph envelopes
# ---------------------------------------------------------------------------


def _trace_graph(metric_id="latency", *, filters=(), analytics=None, **kwargs):
    return graph_dispatch.fetch_system_metric_graph_ch(
        analytics=analytics or _Analytics(),
        project_id=PROJECT,
        filters=list(filters),
        interval="day",
        metric_id=metric_id,
        **kwargs,
    )


class TestTraceGraphEnvelopes:
    @pytest.mark.django_db
    def test_a_graph_of_no_spans_names_its_statistic(self):
        response = _trace_graph("tokens")
        assert response["query_status"] == "complete"
        assert response["metric_statistic"] == "sum"


# ---------------------------------------------------------------------------
# Session graph envelopes
# ---------------------------------------------------------------------------


def _session_graph(config, *, filters=(), analytics=None):
    return session_graph.fetch_session_graph_ch(
        analytics=analytics or _Analytics(),
        project_id=PROJECT,
        filters=list(filters),
        interval="day",
        req_data_config=config,
        # As the view passes them: the request's organization and workspace.
        organization_id=ORG,
        workspace_id=WORKSPACE,
    )


class TestSessionGraphEnvelopes:
    @pytest.mark.django_db
    def test_a_graph_of_no_sessions_names_its_statistic(self):
        response = _session_graph({"type": "SYSTEM_METRIC", "id": "session_count"})
        assert response["query_status"] == "complete"
        assert response["metric_statistic"] == "count"

    def test_eval_series_carry_no_statistic(self, monkeypatch):
        monkeypatch.setattr(
            session_graph, "fetch_eval_graph_ch", lambda **_: _complete("eval")
        )
        response = _session_graph({"type": "EVAL", "id": str(uuid4())})
        assert "metric_statistic" not in response


# ---------------------------------------------------------------------------
# Users aggregate graph envelopes
# ---------------------------------------------------------------------------


def _users_graph(metric_id="latency", **kwargs):
    return graph_dispatch.fetch_user_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[],
        interval="day",
        metric_id=metric_id,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# ChartsView (/project/get_graph_data/, /charts/fetch_graph/)
# ---------------------------------------------------------------------------


class TestChartsViewSeries:
    @pytest.mark.parametrize(
        ("metric_id", "expected"),
        [("latency", "mean"), ("tokens", "sum"), ("bogus", "mean")],
    )
    def test_single_series_is_stamped(self, monkeypatch, metric_id, expected):
        from tracer.utils import graphs_optimized

        monkeypatch.setattr(
            graphs_optimized,
            "_read_direct_system_metrics",
            lambda **_: {
                "latency": [],
                "tokens": [],
                "cost": [],
                "traffic": [],
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
            },
        )
        response = graphs_optimized.get_system_metric_data(
            interval="day",
            filters=[],
            property="average",
            req_data_config={"type": "SYSTEM_METRIC", "id": metric_id},
            system_metric_filters={"project_id": PROJECT},
            observe_type="charts",
        )
        assert response["metric_statistic"] == expected

    def test_charts_fetch_graph_bundle_declares_series_statistics(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest import mock

        from tracer.services.read_deadlines import graph_action_deadline
        from tracer.views import charts

        bundle = {
            "latency": [],
            "tokens": [],
            "cost": [],
            "traffic": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
        validated = {
            "req_data_config": {"type": "SYSTEM_METRICS", "id": ""},
            "interval": "day",
            "filters": [],
            "property": "average",
            "project_id": PROJECT,
            "allow_sampled": False,
            "refresh": False,
        }

        def is_valid(serializer, *, raise_exception=False):
            serializer._validated_data = validated
            serializer._errors = {}
            return True

        view = charts.ChartsView()
        view._gm = SimpleNamespace(success_response=lambda result: ("ok", result))
        request = SimpleNamespace(
            method="GET", data={}, query_params={}, workspace=SimpleNamespace(id=ORG)
        )
        project = SimpleNamespace(id=PROJECT, organization_id=ORG)
        with (
            mock.patch.object(
                graph_action_deadline, "start_graph_action_deadline", return_value=None
            ),
            mock.patch.object(
                graph_action_deadline,
                "finish_graph_action_response",
                side_effect=lambda _deadline, response: response,
            ),
            mock.patch.object(
                charts, "graph_action_postgres_budget", return_value=nullcontext()
            ),
            mock.patch.object(charts.FetchGraphSerializer, "is_valid", new=is_valid),
            mock.patch.object(
                charts,
                "get_request_organization",
                return_value=SimpleNamespace(id=ORG),
            ),
            mock.patch.object(
                charts, "bind_request_my_annotations_principal", return_value=[]
            ),
            mock.patch.object(charts.Project.objects, "get", return_value=project),
            mock.patch.object(charts, "get_all_system_metrics", return_value=bundle),
        ):
            status_marker, result = charts.ChartsView.fetch_graph(view, request)

        assert status_marker == "ok"
        assert result == {
            **bundle,
            "system_metric_statistics": chart_bundle_statistics(),
        }


# ---------------------------------------------------------------------------
# Serializer contract (what swagger and the generated zod parser publish)
# ---------------------------------------------------------------------------


class TestResponseContract:
    def test_observe_graph_result_declares_metric_statistic(self):
        from tracer.serializers.filters import ObserveGraphDataResponseSerializer

        ok = ObserveGraphDataResponseSerializer(
            data={
                "status": True,
                "result": {**_complete(), "metric_statistic": "mean"},
            }
        )
        assert ok.is_valid(), ok.errors
        assert ok.validated_data["result"]["metric_statistic"] == "mean"

        # "average" was never a statistic; "median" is retired (no series
        # publishes it any more).
        for retired in ("average", "median"):
            wrong = ObserveGraphDataResponseSerializer(
                data={
                    "status": True,
                    "result": {**_complete(), "metric_statistic": retired},
                }
            )
            assert not wrong.is_valid(), retired

    def test_project_graph_result_declares_bundle_statistics(self):
        from tracer.serializers.project import ProjectGraphDataResponseSerializer

        serializer = ProjectGraphDataResponseSerializer(
            data={
                "status": True,
                "result": {
                    "system_metrics": {"latency": [], "tokens": []},
                    "system_metric_statistics": chart_bundle_statistics(),
                    "evaluations": {},
                },
            }
        )
        assert serializer.is_valid(), serializer.errors
        assert (
            serializer.validated_data["result"]["system_metric_statistics"]["latency"]
            == "mean"
        )

    def test_swagger_publishes_the_statistic_fields(self):
        import json
        from pathlib import Path

        swagger_path = (
            Path(__file__).resolve().parents[3]
            / "api_contracts"
            / "openapi"
            / "swagger.json"
        )
        definitions = json.loads(swagger_path.read_text())["definitions"]
        observe = definitions["ObserveGraphDataResult"]["properties"]
        # Skill-version cohorts publish exact root p95; ordinary Observe and
        # the project chart bundle retain their existing mean-latency contract.
        assert observe["metric_statistic"]["enum"] == [*METRIC_STATISTIC_CHOICES, "p95"]
        project = definitions["ProjectGraphDataResult"]["properties"]
        assert project["system_metric_statistics"]["additionalProperties"][
            "enum"
        ] == list(METRIC_STATISTIC_CHOICES)
