"""An affordable Sessions latency chart is computed inline, not queued.

Every Sessions latency chart is an exact snapshot, and in the US deployment
the exact worker has one slot for every tenant: a small tenant's 0.3-1.6 s
chart waited behind the largest tenant's 30-day read. Before the job is
scheduled, ``fetch_session_graph_ch`` now sends one ``EXPLAIN ESTIMATE`` of
the lean statement's root read (project, window, ``is_deleted = 0``,
``parent_span_id = ''``, a session) with a small server cap. At or below
``SESSION_GRAPH_INLINE_MAX_ESTIMATED_ROWS`` (0 disables) the SAME statement
runs inline on the interactive wall with the interactive settings (one
thread) and the chart is returned complete, not cached. Otherwise - a larger
or unknown estimate, a shape that is not the lean one, a lane that cannot
carry per-query settings, or an inline read stopped at the wall - the
background path is unchanged.

Inline is tried only on a true cache miss (a hit is served, a running refresh
is polled, an explicit refresh of a hit goes to the worker), with at most half
of what is left of the wall, and a scope whose inline read failed goes
straight to the worker for a backoff: the browser gives up on a request after
30 s and stops polling, so the fallback must answer inside that.

The live equality of the inline and background numbers against an oracle is
in ``test_latency_mean_parity_ch25`` (``session/inline/none``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings

PROJECT_ID = "7c3a2b11-0000-4000-8000-00000000e001"
ORGANIZATION_ID = "7c3a2b11-0000-4000-8000-00000000e0a1"
WORKSPACE_ID = "7c3a2b11-0000-4000-8000-00000000e0b1"
LO = datetime(2026, 9, 20, 0, 0, tzinfo=UTC)
HI = LO + timedelta(hours=6)
NAMESPACE = "observe-session-system-graph"
ESTIMATE_COLUMNS = ["database", "table", "parts", "rows", "marks"]

WINDOW = {
    "column_id": "created_at",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [LO.isoformat(), HI.isoformat()],
    },
}


def _system(column, filter_type, op, value):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": filter_type,
            "filter_op": op,
            "filter_value": value,
        },
    }


LEAN_SHAPES = {
    "window": [WINDOW],
    "duration": [WINDOW, _system("duration", "number", "greater_than", 5)],
    "session_id": [
        WINDOW,
        _system(
            "session_id", "text", "not_in", ["11111111-1111-4111-8111-111111111111"]
        ),
    ],
}
NOT_LEAN_SHAPES = {
    "model": [WINDOW, _system("model", "text", "equals", "gpt-x")],
    "attribute": [
        WINDOW,
        {
            "column_id": "customer_tier",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "gold",
            },
        },
    ],
    "first_message": [WINDOW, _system("first_message", "text", "contains", "hi")],
}

GRAPH_ROWS = [
    {"time_bucket": LO + timedelta(hours=1), "value": 812.25, "primary_traffic": 3},
    {"time_bucket": LO + timedelta(hours=4), "value": 40.5, "primary_traffic": 1},
]


def _estimate(rows):
    def respond(call):
        del call
        return SimpleNamespace(
            data=[
                {
                    "database": "db",
                    "table": "spans",
                    "parts": 1,
                    "rows": rows,
                    "marks": 1,
                }
            ],
            columns=list(ESTIMATE_COLUMNS),
        )

    return respond


def _graph(call):
    del call
    return SimpleNamespace(
        data=[dict(row) for row in GRAPH_ROWS],
        columns=["time_bucket", "value", "primary_traffic"],
    )


class _Analytics:
    """Records each statement with the timeout, settings and server cap."""

    def __init__(self, *, estimate=None, graph=_graph, per_query_settings=True):
        self.calls = []
        self._estimate = estimate or _estimate(1_000)
        self._graph = graph
        self.supports_per_query_read_settings = per_query_settings

    def execute_ch_query(
        self,
        query,
        params=None,
        timeout_ms=None,
        settings=None,
        *,
        server_execution_cap_ms=None,
    ):
        call = SimpleNamespace(
            query=query,
            params=dict(params or {}),
            timeout_ms=timeout_ms,
            settings=dict(settings or {}),
            cap=server_execution_cap_ms,
        )
        self.calls.append(call)
        if "EXPLAIN ESTIMATE" in query:
            return self._estimate(call)
        return self._graph(call)

    def estimates(self):
        return [call for call in self.calls if "EXPLAIN ESTIMATE" in call.query]

    def graphs(self):
        return [call for call in self.calls if "EXPLAIN ESTIMATE" not in call.query]


class _Scheduled(list):
    """Scheduling calls; cache-only probes are kept apart in ``probes``.

    ``cached`` is what the cache holds for the identity (``None`` = a true
    miss); a probe serves it as the real cache would, and never schedules.
    """

    def __init__(self):
        super().__init__()
        self.probes = []
        self.cached = None


@pytest.fixture(autouse=True)
def _clear_cache():
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


@pytest.fixture()
def scheduled(monkeypatch):
    from tracer.services.trajectdb import session_graph

    calls = _Scheduled()

    def read_or_schedule(namespace, identity, **kwargs):
        call = SimpleNamespace(namespace=namespace, identity=identity, **kwargs)
        if kwargs.get("schedule_on_miss", True) is False:
            calls.probes.append(call)
            if calls.cached is not None:
                return dict(calls.cached)
            return {
                **kwargs["pending_payload"],
                "query_refreshing": False,
                "query_refresh_failed": False,
            }
        calls.append(call)
        if calls.cached is not None:
            return {**calls.cached, "query_refreshing": True}
        return {**kwargs["pending_payload"], "query_refreshing": True}

    monkeypatch.setattr(
        session_graph, "read_or_schedule_exact_snapshot", read_or_schedule
    )
    return calls


def _fetch(analytics, filters, metric_id="latency", **kwargs):
    from tracer.services.trajectdb.session_graph import fetch_session_graph_ch

    return fetch_session_graph_ch(
        analytics=analytics,
        project_id=PROJECT_ID,
        filters=filters,
        interval="hour",
        req_data_config={"type": "SYSTEM_METRIC", "id": metric_id},
        # As the view passes them: the request's organization and workspace.
        organization_id=ORGANIZATION_ID,
        workspace_id=WORKSPACE_ID,
        **kwargs,
    )


def _points(payload):
    points = {}
    for point in payload["data"]:
        stamp = datetime.fromisoformat(str(point["timestamp"]))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        points[stamp.astimezone(UTC)] = point
    return points


def _raises(exc):
    def respond(call):
        del call
        raise exc

    return respond


USAGE_FILTER_SHAPES = {
    "total_cost": [WINDOW, _system("total_cost", "number", "less_than", 10)],
    "total_tokens": [WINDOW, _system("total_tokens", "number", "greater_than", 1)],
}


@pytest.mark.unit
def test_the_threshold_is_a_registered_runtime_setting_documented_for_operators():
    from tfc.settings.runtime_setting_specs import RUNTIME_NUMERIC_SETTING_SPECS

    name = "SESSION_GRAPH_INLINE_MAX_ESTIMATED_ROWS"
    spec = RUNTIME_NUMERIC_SETTING_SPECS[name]
    assert (
        spec.parse(name)
        == 2_000_000
        == settings.SESSION_GRAPH_INLINE_MAX_ESTIMATED_ROWS
    )
    assert spec.parse(name, "") == 2_000_000
    assert spec.parse(name, "0") == 0  # off
    with pytest.raises(ValueError, match=name):
        spec.parse(name, "-1")
    env_example = Path(__file__).resolve().parents[2] / ".env.example"
    assert f"\n{name}=2000000\n" in env_example.read_text()


# A scope the estimate misjudges must not cost every request the whole wall.
# The browser's first request gives up after 30 s (AGGREGATION_REQUEST_TIMEOUT_MS)
# and then stops polling, so an inline read that ran to the view's 30 s wall
# before the fallback answered hid the cached or pending chart for good - on
# every reload, even after the worker had published a complete snapshot.

COMPLETE_SNAPSHOT = {
    "metric_name": "latency",
    "data": [{"timestamp": LO.isoformat(), "value": 7.0, "primary_traffic": 1}],
    "query_complete": True,
    "query_status": "complete",
    "query_sampled": False,
    "query_refreshing": False,
    "query_refresh_failed": False,
    "query_cached": True,
    "metric_statistic": "mean",
}


# Classifying a shape must not read metadata on the request path: a
# has_annotation filter can never be the lean shape, and building its
# membership plan read PostgreSQL - during an outage that answered HTTP 500
# where the background path answers pending.


def _has_annotation(complete):
    return _system("has_annotation", "boolean", "equals", complete)


