"""Cached Pass/Fail eval graphs must name the verdict they plot."""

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
    ("namespace", "payload", "accepted"),
    [
        ("observe-eval-graph", {"metric_name": CONFIG_ID, "data": []}, False),
        ("observe-eval-graph", [], False),
        ("observe-eval-graph", {"data": [], "pass_fail_value": False}, True),
        ("observe-eval-graph", {"data": [], "pass_fail_value": True}, True),
        ("observe-eval-graph", {"data": [], "pass_fail_value": None}, True),
        ("observe-eval-chart-series", [{"data": []}], True),
        ("observe-agent-graph", {"nodes": []}, True),
    ],
)
def test_snapshot_names_its_verdict(namespace, payload, accepted):
    assert graph_dispatch._snapshot_names_its_verdict(namespace, payload) is accepted


def test_unmarked_eval_snapshot_is_not_served(monkeypatch):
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
    marked = {
        "metric_name": CONFIG_ID,
        "data": [],
        "pass_fail_value": False,
        graph_dispatch.EXACT_WINDOW_BOUNDS_FIELD: (
            graph_dispatch.EXACT_WINDOW_BOUNDS_MICROSECOND
        ),
        graph_dispatch.EVAL_CHOICE_DENOMINATOR_FIELD: (
            graph_dispatch.EVAL_CHOICE_DENOMINATOR_COMPLETED
        ),
        graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD: (
            graph_dispatch.OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION
        ),
    }
    stale = {key: value for key, value in marked.items() if key != "pass_fail_value"}

    assert accept(marked)
    assert not accept(stale)


@pytest.mark.parametrize(
    ("namespace", "served_keeps_verdict"),
    [("observe-eval-graph", False), ("observe-annotation-graph", True)],
)
def test_cached_verdict_marker_is_not_served(
    monkeypatch, namespace, served_keeps_verdict
):
    cached = {
        "metric_name": CONFIG_ID,
        "data": [{"timestamp": "2026-01-01", "value": 40.0}],
        "pass_fail_value": False,
        graph_dispatch.EXACT_WINDOW_BOUNDS_FIELD: (
            graph_dispatch.EXACT_WINDOW_BOUNDS_MICROSECOND
        ),
        graph_dispatch.EVAL_CHOICE_DENOMINATOR_FIELD: (
            graph_dispatch.EVAL_CHOICE_DENOMINATOR_COMPLETED
        ),
        graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD: (
            graph_dispatch.OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION
        ),
    }
    snapshot = dict(cached)

    def read_or_schedule(namespace, identity, **kwargs):
        assert kwargs["accept_snapshot"](snapshot)
        return snapshot

    monkeypatch.setattr(
        graph_dispatch, "read_or_schedule_exact_snapshot", read_or_schedule
    )
    served = graph_dispatch._read_or_refresh_exact_graph(
        namespace=namespace,
        identity={"project_id": PROJECT_ID},
        refresh=False,
        pending_payload={},
    )

    assert ("pass_fail_value" in served) is served_keeps_verdict
    assert graph_dispatch.EXACT_WINDOW_BOUNDS_FIELD not in served
    assert graph_dispatch.EVAL_CHOICE_DENOMINATOR_FIELD not in served
    assert served["data"] == cached["data"]
    assert snapshot == cached


def test_inline_eval_graph_does_not_serve_the_verdict_marker(monkeypatch):
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_raw_log_membership_read",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        graph_dispatch,
        "read_exact_eval_graph",
        lambda **_kwargs: {
            "metric_name": CONFIG_ID,
            "data": [{"timestamp": "2026-01-01", "value": 40.0}],
            "pass_fail_value": False,
        },
    )

    served = graph_dispatch.fetch_eval_graph_ch(
        analytics=object(),
        project_id=PROJECT_ID,
        filters=[],
        interval="day",
        req_data_config={"id": CONFIG_ID, "output_type": "bool", "value": False},
    )

    assert "pass_fail_value" not in served
    assert served["data"] == [{"timestamp": "2026-01-01", "value": 40.0}]
