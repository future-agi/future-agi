"""Cached Pass/Fail eval graphs from a worker that ignored the verdict are misses."""

from __future__ import annotations

from typing import Any

import pytest

from tracer.services.clickhouse import graph_dispatch

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
CONFIG_ID = "22222222-2222-4222-8222-222222222222"


def test_background_eval_graph_identity_carries_the_payload_version(monkeypatch):
    scheduled: dict[str, Any] = {}
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_raw_log_membership_read",
        lambda **_kwargs: object(),
    )

    def schedule(**kwargs):
        scheduled.update(kwargs)
        return {"query_status": "pending"}

    monkeypatch.setattr(graph_dispatch, "_schedule_unaffordable_graph_read", schedule)

    graph_dispatch.fetch_eval_graph_ch(
        analytics=object(),
        project_id=PROJECT_ID,
        filters=[],
        interval="day",
        req_data_config={"id": CONFIG_ID, "output_type": "bool", "value": False},
    )

    assert scheduled["namespace"] == "observe-eval-graph"
    assert (
        scheduled["identity"]["payload_version"]
        == graph_dispatch.OBSERVE_EVAL_GRAPH_PAYLOAD_VERSION
    )


@pytest.mark.parametrize(
    ("namespace", "version"),
    [
        ("observe-eval-graph", graph_dispatch.OBSERVE_EVAL_GRAPH_PAYLOAD_VERSION),
        ("observe-system-graph", graph_dispatch.OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION),
        (
            "observe-eval-chart-series",
            graph_dispatch.OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
        ),
    ],
)
def test_worker_stamps_the_version_of_its_namespace(namespace, version):
    stamped = graph_dispatch.stamp_graph_payload_version(namespace, {"data": []})

    assert stamped[graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD] == version
    assert graph_dispatch._snapshot_has_current_version(namespace, stamped)


def _cached_eval_graph(computed_version: int) -> dict[str, Any]:
    return {
        "metric_name": CONFIG_ID,
        "data": [{"timestamp": "2026-01-01", "value": 40.0}],
        graph_dispatch.EXACT_WINDOW_BOUNDS_FIELD: (
            graph_dispatch.EXACT_WINDOW_BOUNDS_MICROSECOND
        ),
        graph_dispatch.EVAL_CHOICE_DENOMINATOR_FIELD: (
            graph_dispatch.EVAL_CHOICE_DENOMINATOR_COMPLETED
        ),
        graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD: computed_version,
    }


def test_eval_snapshot_an_older_worker_computed_is_not_served(monkeypatch):
    captured: dict[str, Any] = {}

    def read_or_schedule(namespace, identity, **kwargs):
        captured["accept"] = kwargs["accept_snapshot"]
        return {"query_status": "pending"}

    monkeypatch.setattr(
        graph_dispatch, "read_or_schedule_exact_snapshot", read_or_schedule
    )
    graph_dispatch._read_or_refresh_exact_graph(
        namespace="observe-eval-graph",
        identity={"project_id": PROJECT_ID},
        refresh=False,
        pending_payload={},
    )
    accept = captured["accept"]

    assert accept(
        _cached_eval_graph(graph_dispatch.OBSERVE_EVAL_GRAPH_PAYLOAD_VERSION)
    )
    # An older worker taking a version-8 job stamps the system version (7).
    assert not accept(
        _cached_eval_graph(graph_dispatch.OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION)
    )
