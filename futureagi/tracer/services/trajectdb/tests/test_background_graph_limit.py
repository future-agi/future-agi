"""A background graph refresh has the background wall, not the 5 interactive
seconds, for every graph it can make.

    pytest --noconftest tracer/services/trajectdb/tests/test_background_graph_limit.py
"""

from __future__ import annotations

import pytest
from django.conf import settings

from tracer.services.trajectdb import exact_graph_reads, session_graph
from tracer.services.trajectdb.graph_dispatch import GRAPH_QUERY_TIMEOUT_MS
from tracer.tasks import exact_aggregation

IDENTITY = {
    "project_id": "00000000-0000-4000-8000-000000000001",
    "filters": [],
    "interval": "day",
    "metric_id": "latency",
    "req_data_config": {"id": "x"},
}


@pytest.mark.parametrize(
    "namespace, module, reader",
    [
        ("observe-agent-graph", exact_graph_reads, "fetch_agent_graph_ch"),
        ("observe-system-graph", exact_graph_reads, "fetch_system_metric_graph_ch"),
        ("observe-user-system-graph", exact_graph_reads, "fetch_user_system_metric_graph_ch"),
        ("observe-session-system-graph", session_graph, "fetch_session_graph_ch"),
        ("observe-eval-graph", exact_graph_reads, "fetch_eval_graph_ch"),
        ("observe-annotation-graph", exact_graph_reads, "fetch_annotation_graph_ch"),
    ],
)  # fmt: skip
def test_every_graph_gets_the_background_wall(monkeypatch, namespace, module, reader):
    given = {}
    monkeypatch.setattr(settings, "GRAPH_BACKGROUND_WALL_MS", 123_456)
    monkeypatch.setattr(
        exact_aggregation, "_reauthorize_exact_observe_project", lambda identity: None
    )
    # The last function before the statements are run.
    monkeypatch.setattr(module, reader, lambda **options: given.update(options))
    exact_aggregation._observe_payload(namespace, dict(IDENTITY))
    limit = given.get("timeout_ms", given.get("wall_deadline_ms"))
    assert limit == 123_456 > GRAPH_QUERY_TIMEOUT_MS
