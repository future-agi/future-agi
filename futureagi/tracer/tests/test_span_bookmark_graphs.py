"""Exercise both graph endpoints, the real snapshot keys and worker SQL."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from django.core.cache.backends.locmem import LocMemCache
from rest_framework.test import APIClient

from tracer.models.project import Project
from tracer.models.trace import TraceOverlay
from tracer.services import exact_aggregation_cache as snapshots
from tracer.services.clickhouse.external_id_sets import externalize_id_sets
from tracer.tasks import exact_aggregation as worker
from tracer.tests._graph_cost_stub import affordable_scan_estimate

SYSTEM = "observe-system-graph"
AGENT = "observe-agent-graph"
FILTERS = [
    {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": ["2026-09-01T00:00:00Z", "2026-09-02T00:00:00Z"],
        },
    },
    {
        "column_id": "trace_bookmarked",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": True,
        },
    },
]


def _request(
    client: APIClient, namespace: str, project_id: str, *, refresh: bool = False
) -> dict[str, Any]:
    if namespace == AGENT:
        response = client.get(
            "/tracer/trace/agent_graph/",
            {
                "project_id": project_id,
                "observe_type": "span",
                "filters": json.dumps(FILTERS),
                "refresh": str(refresh).lower(),
            },
        )
    else:
        url = "/tracer/observation-span/get_graph_methods/"
        response = client.post(
            f"{url}?refresh={str(refresh).lower()}",
            {
                "project_id": project_id,
                "filters": FILTERS,
                "interval": "day",
                "property": "average",
                "req_data_config": {"id": "latency", "type": "SYSTEM_METRIC"},
            },
            format="json",
        )
    assert response.status_code == 200, response.content
    result: dict[str, Any] = json.loads(response.content)["result"]
    return result


class _GraphReads:
    """Record the statements at the driver boundary, after both real builders."""

    def __init__(self) -> None:
        self.reads: list[tuple[str, dict[str, Any]]] = []

    def execute_ch_query(
        self, query: str, params: dict[str, Any], **kwargs: Any
    ) -> SimpleNamespace:
        if "EXPLAIN ESTIMATE" in query:
            return affordable_scan_estimate()
        self.reads.append((query, params))
        return SimpleNamespace(
            data=[],
            columns=[
                "time_bucket",
                "avg_latency",
                "total_tokens",
                "avg_cost",
                "traffic_count",
                "prompt_tokens",
                "completion_tokens",
                "error_rate",
            ],
        )

    def check_scope(self, project_id: str, expected: tuple[str, ...]) -> None:
        ((sql, params),) = self.reads
        self.reads.clear()
        assert str(params["project_id"]) == project_id
        if not expected:
            assert "0 = 1" in sql
            return
        assert "trace_id IN" in sql
        assert expected in params.values()
        if len(expected) > 1000:
            statement, _, tables = externalize_id_sets(sql, params)
            (table,) = tables
            assert f"IN (SELECT id FROM {table['name']})" in statement
            assert tuple(row["id"] for row in table["data"]) == expected


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("namespace", [SYSTEM, AGENT])
@pytest.mark.parametrize("size", [0, 1, 64, 65, 1001, 5001])
def test_bookmark_graph_snapshot_and_worker(
    auth_client: APIClient,
    observe_project: Project,
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    size: int,
) -> None:
    project_id = str(observe_project.id)
    ids = [UUID(int=i) for i in range(1, size + 1)]
    TraceOverlay.objects.bulk_create(
        [
            TraceOverlay(project_id=project_id, trace_id=key, bookmarked=True)
            for key in reversed(ids)
        ]
    )
    # Tie the timestamps to exercise the secondary ordering. At the cap the
    # oldest trace sorts first by ID and must still be left out.
    overlays = TraceOverlay.objects.filter(project_id=project_id)
    overlays.update(updated_at=datetime(2026, 9, 1, tzinfo=UTC))
    if size > 5000:
        overlays.filter(trace_id=ids[0]).update(
            updated_at=datetime(2026, 8, 1, tzinfo=UTC)
        )
    expected = tuple(str(key) for key in ids[-5000:])
    TraceOverlay.objects.create(project_id=uuid4(), trace_id=uuid4(), bookmarked=True)

    reads = _GraphReads()
    enqueue = MagicMock(return_value=True)
    monkeypatch.setattr(snapshots, "cache", LocMemCache(str(uuid4()), {}))
    monkeypatch.setattr(
        snapshots, "_configured_exact_aggregation_task_queue", lambda: "test"
    )
    monkeypatch.setattr(snapshots, "_enqueue_exact_refresh", enqueue)
    monkeypatch.setattr(
        "tracer.views.observation_span.V2AnalyticsQueryService", lambda: reads
    )
    monkeypatch.setattr(worker, "_exact_observe_analytics", lambda: nullcontext(reads))

    if namespace == SYSTEM:
        direct = _request(auth_client, namespace, project_id)
        assert direct["query_complete"] is True
        reads.check_scope(project_id, expected)
        enqueue.assert_not_called()

    pending = _request(auth_client, namespace, project_id, refresh=True)
    assert pending["query_status"] == "pending"
    enqueue.assert_called_once()
    queued, identity, claim, _ = enqueue.call_args.args
    assert queued == namespace
    assert identity["observe_type"] == "span"
    assert len(identity["bookmark_digest"]) == 32
    assert sorted(item["column_id"] for item in identity["filters"]) == [
        "created_at",
        "trace_bookmarked",
    ]
    assert len(json.dumps(identity)) < 2048
    if expected:
        assert expected[0] not in json.dumps(identity)
    key = snapshots.snapshot_cache_key(namespace, identity)
    payload = worker._load_exact_payload(namespace, identity)
    reads.check_scope(project_id, expected)
    assert snapshots.snapshot_cache_key(namespace, identity) == key
    assert snapshots.publish_exact_snapshot_for_refresh(
        namespace, identity, payload, claim
    )
    snapshots.finish_exact_refresh(namespace, identity, claim, succeeded=True)
    hit = _request(auth_client, namespace, project_id)
    assert hit["query_cached"] is True
    assert not reads.reads
    enqueue.assert_called_once()

    # Invalidate on addition, removal and even a same-size replacement.
    if size == 0:
        TraceOverlay.objects.create(
            project_id=project_id, trace_id=uuid4(), bookmarked=True
        )
    elif size == 1:
        overlays.update(bookmarked=False)
    else:
        overlays.filter(trace_id=ids[-1]).update(trace_id=uuid4())
    with pytest.raises(ValueError, match="Span bookmarks changed"):
        worker._load_exact_payload(namespace, identity)
    assert not reads.reads
    enqueue.reset_mock()
    changed = _request(auth_client, namespace, project_id, refresh=True)
    assert changed["query_status"] == "pending"
    enqueue.assert_called_once()
    replacement = enqueue.call_args.args[1]
    assert replacement["filters"] == identity["filters"]
    assert replacement["bookmark_digest"] != identity["bookmark_digest"]
    assert snapshots.snapshot_cache_key(namespace, replacement) != key
