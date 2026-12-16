"""A trace dashboard refresh must not share its key with pre-extrapolation data."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from django.core.cache.backends.locmem import LocMemCache
from django.test import override_settings

from tracer.services import exact_aggregation_cache as snapshots
from tracer.tasks import exact_aggregation
from tracer.views import dashboard


@override_settings(EXACT_AGGREGATION_TASK_QUEUE="exact_aggregation")
def test_cost_poll_misses_predeploy_snapshot_and_hits_current_worker_result(
    monkeypatch,
):
    workspace = SimpleNamespace(id=str(uuid4()), organization_id=str(uuid4()))
    project_id = str(uuid4())
    query = {
        "project_ids": [project_id],
        "time_range": {
            "custom_start": "2026-01-01T00:00:00Z",
            "custom_end": "2026-01-02T00:00:00Z",
        },
        "metrics": [
            {
                "type": "system_metric",
                "id": "cost",
                "name": "cost",
                "aggregation": "sum",
            }
        ],
    }
    projects = Mock()
    projects.filter.return_value.values_list.return_value = [project_id]
    monkeypatch.setattr(
        dashboard, "_project_queryset_for_dashboard_scope", lambda _: projects
    )
    monkeypatch.setattr(snapshots, "cache", LocMemCache(str(uuid4()), {}))
    task = exact_aggregation.refresh_exact_aggregation_snapshot
    enqueue = Mock(return_value=None)
    monkeypatch.setattr(task, "apply_async", enqueue)

    def request(*, refresh=False):
        response = dashboard.DashboardWidgetViewSet()._execute_ch_query_config(
            query, workspace, refresh=refresh
        )
        assert response.status_code == 200
        return response.data["result"]

    # Capture the actual frozen configuration the view sends the worker. Nothing
    # is computed yet, so a poll should have no renderable *current* snapshot.
    assert request(refresh=True)["query_status"] == "pending"
    enqueue.assert_called_once()
    job = enqueue.call_args.kwargs["kwargs"]
    namespace, identity = job["namespace"], job["identity"]
    assert namespace == "dashboard-query"
    old_identity = {
        "workspace_id": workspace.id,
        "query_config": identity["query_config"],
        "trace_snapshot_semantics": "physical-latest-complete-series-v2",
        "trace_period_aggregate_semantics": "grouping-sets-v1",
    }
    complete = {
        "query_complete": True,
        "query_sampled": False,
        "query_status": "complete",
    }
    old_metric = {**complete, "id": "cost", "series": [{"aggregate_value": 2.0}]}
    snapshots.publish_exact_snapshot(
        namespace, old_identity, {**complete, "metrics": [old_metric]}
    )

    polled = request()
    assert polled["query_status"] == "pending", "served unweighted $2 from old cache"
    assert polled["metrics"] == []

    # Isolate the computation for a $2 span at ratio 0.25; exercise the real
    # worker's token-fenced publication, then poll the public cache again.
    new_metric = {**old_metric, "estimated": True, "series": [{"aggregate_value": 8.0}]}
    compute = Mock(
        return_value={**complete, "estimated": True, "metrics": [new_metric]}
    )
    monkeypatch.setattr(exact_aggregation, "_dashboard_payload", compute)
    # Exercise the worker body, not Temporal's database-connection cleanup.
    # The latter may touch a connection left open by an earlier Django test.
    task.__wrapped__(**job)
    compute.assert_called_once_with(identity)
    served = request()
    assert served["query_cached"] is True
    assert served["estimated"] is True
    assert served["metrics"][0] == new_metric
    old = snapshots.read_exact_snapshot(namespace, old_identity)
    assert old["metrics"] == [old_metric]
