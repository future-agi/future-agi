import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import override_settings

from tracer.services.trajectdb.exact_graph_reads import (
    ExactGraphReadError,
    output_bucket_partitions,
    read_exact_all_system_metrics,
    read_exact_session_system_graph,
    read_exact_system_graph,
    read_exact_user_system_graph,
)
from tracer.services.exact_aggregation_cache import (
    EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS,
    EXACT_AGGREGATION_SCHEDULE_TO_START_TIMEOUT_SECONDS,
    EXACT_AGGREGATION_WORKFLOW_EXECUTION_TIMEOUT_SECONDS,
    EXACT_AGGREGATION_WORKFLOW_RUN_TIMEOUT_SECONDS,
    GROUPED_FILTER_DASHBOARD_NAMESPACE,
    ORDERED_DASHBOARD_NAMESPACE,
    SOURCE_SCOPED_DASHBOARD_NAMESPACE,
    _exact_refresh_workflow_task_id,
    begin_exact_refresh,
    exact_payload_is_complete,
    exact_refresh_state,
    finish_exact_refresh,
    normalize_exact_observe_identity,
    publish_exact_snapshot,
    publish_exact_snapshot_for_refresh,
    read_exact_snapshot,
    read_or_schedule_exact_snapshot,
    refresh_claim_is_current,
    snapshot_cache_key,
)


def _time_filter(start: datetime, end: datetime) -> dict:
    return {
        "column_id": "start_time",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start, end],
        },
    }


def _combined_session_filters(start: datetime, end: datetime) -> list[dict]:
    return [
        _time_filter(start, end),
        {
            "column_id": "status",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "ERROR",
            },
        },
        {
            "column_id": "session_id",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["11111111-1111-4111-8111-111111111111"],
            },
        },
        {
            "column_id": "duration",
            "filter_config": {
                "filter_type": "number",
                "filter_op": "greater_than_or_equal",
                "filter_value": 5,
            },
        },
        {
            "column_id": "first_message",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "contains",
                "filter_value": "hello",
            },
        },
    ]


@pytest.mark.unit
def test_output_partitions_only_cut_on_bucket_boundaries():
    start = datetime(2026, 8, 1, 0, 17)
    end = datetime(2026, 8, 1, 8, 42)

    partitions = output_bucket_partitions(start, end, "hour", max_buckets=3)

    assert partitions == (
        (start, datetime(2026, 8, 1, 3, 0)),
        (datetime(2026, 8, 1, 3, 0), datetime(2026, 8, 1, 6, 0)),
        (datetime(2026, 8, 1, 6, 0), end),
    )


@pytest.mark.unit
def test_output_partitions_preserve_utc_cut_instants_for_offset_window():
    plus_0530 = timezone(timedelta(hours=5, minutes=30))
    start = datetime(2026, 8, 1, 5, 30, tzinfo=plus_0530)
    end = start + timedelta(hours=3)

    partitions = output_bucket_partitions(start, end, "hour", max_buckets=1)

    first_cut = datetime(2026, 8, 1, 1, tzinfo=UTC)
    second_cut = datetime(2026, 8, 1, 2, tzinfo=UTC)
    assert partitions == (
        (start, first_cut),
        (first_cut, second_cut),
        (second_cut, end),
    )


@pytest.mark.unit
def test_exact_span_scan_aligns_partial_window_to_storage_identity_hour():
    start = datetime(2026, 8, 1, 0, 2)
    end = datetime(2026, 8, 1, 0, 14)

    class Analytics:
        def __init__(self):
            self.calls = []

        def execute(self, query, params, **_kwargs):
            self.calls.append((query, dict(params)))
            return SimpleNamespace(data=[], columns=["time_bucket"])

    analytics = Analytics()
    result = read_exact_system_graph(
        analytics=analytics,
        project_id="11111111-1111-4111-8111-111111111111",
        filters=_exact_multi_filters(start, end),
        interval="minute",
        metric_id="traffic",
        observe_type="span",
    )

    assert len(analytics.calls) == 1
    query, params = analytics.calls[0]
    assert params["graph_partition_start"] == datetime(2026, 8, 1, 0, 0)
    assert params["graph_partition_end"] == datetime(2026, 8, 1, 1, 0)
    assert params["graph_contribution_start"] == start
    assert params["graph_contribution_end"] == end
    prewhere = query.split("PREWHERE", 1)[1].split("GROUP BY", 1)[0]
    assert "graph_partition_start" in prewhere
    assert "graph_partition_end" in prewhere
    assert "graph_contribution_start" not in prewhere
    assert "graph_contribution_end" not in prewhere
    assert result["query_count"] == 1


@pytest.mark.unit
def test_exact_empty_payload_is_atomically_cacheable():
    cache.clear()
    payload = {
        "metric_name": "latency",
        "data": [],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }

    published = publish_exact_snapshot("test-empty", {"project": "p"}, payload)

    assert published["data"] == []
    assert published["query_cached"] is False
    assert published["query_completed_at"]


@pytest.mark.unit
@pytest.mark.parametrize("query_sampled", [None, True, "false", 0])
def test_exact_payload_requires_explicit_false_sampling_attestation(query_sampled):
    payload = {
        "data": [],
        "query_complete": True,
        "query_status": "complete",
    }
    if query_sampled is not None:
        payload["query_sampled"] = query_sampled

    assert exact_payload_is_complete(payload) is False


@pytest.mark.unit
def test_exact_payload_rejects_child_metric_without_sampling_attestation():
    payload = {
        "metrics": [
            {
                "data": [],
                "query_complete": True,
                "query_status": "complete",
            }
        ],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }

    assert exact_payload_is_complete(payload) is False


@pytest.mark.unit
def test_refresh_failure_serves_prior_exact_snapshot_without_replacing_it():
    cache.clear()
    identity = {"project": "p", "metric": "latency"}
    first = publish_exact_snapshot(
        "test-refresh",
        identity,
        {
            "metric_name": "latency",
            "data": [{"timestamp": "2026-08-01T00:00:00", "value": 4}],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        },
    )

    token = begin_exact_refresh("test-refresh", identity)
    assert token
    finish_exact_refresh(
        "test-refresh",
        identity,
        token,
        succeeded=False,
    )

    stale = read_or_schedule_exact_snapshot(
        "test-refresh",
        identity,
        refresh=False,
        pending_payload={
            "metric_name": "latency",
            "data": [],
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
        },
    )

    assert stale["data"] == first["data"]
    assert stale["query_completed_at"] == first["query_completed_at"]
    assert stale["query_cached"] is True
    assert stale["query_refresh_failed"] is True
    assert stale["query_refreshing"] is False


@pytest.mark.unit
@override_settings(EXACT_AGGREGATION_TASK_QUEUE="exact_aggregation")
def test_cold_miss_is_pending_poll_dedupes_then_exact_publish_becomes_visible():
    cache.clear()
    identity = {"project": "p", "metric": "traffic"}
    pending = {
        "metric_name": "traffic",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        first = read_or_schedule_exact_snapshot(
            "test-cold", identity, refresh=False, pending_payload=pending
        )
        second = read_or_schedule_exact_snapshot(
            "test-cold", identity, refresh=False, pending_payload=pending
        )

    assert first["query_status"] == "pending"
    assert first["query_refreshing"] is True
    assert second["query_status"] == "pending"
    assert enqueue.call_count == 1
    task_kwargs = enqueue.call_args.kwargs["kwargs"]
    assert enqueue.call_args.kwargs["queue"] == "exact_aggregation"
    assert enqueue.call_args.kwargs["task_id"].startswith("exact-aggregation-")
    from temporalio.common import WorkflowIDConflictPolicy

    assert (
        enqueue.call_args.kwargs["id_conflict_policy"]
        == WorkflowIDConflictPolicy.USE_EXISTING
    )
    assert enqueue.call_args.kwargs["dispatch_timeout_seconds"] == 2.0

    exact = publish_exact_snapshot(
        "test-cold",
        identity,
        {
            "metric_name": "traffic",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        },
    )
    finish_exact_refresh(
        "test-cold",
        identity,
        task_kwargs["refresh_token"],
        succeeded=True,
    )
    polled = read_or_schedule_exact_snapshot(
        "test-cold", identity, refresh=False, pending_payload=pending
    )

    assert polled["query_status"] == "complete"
    assert polled["query_completed_at"] == exact["query_completed_at"]
    assert polled["query_refreshing"] is False


@pytest.mark.unit
def test_cache_only_probe_does_not_enqueue_a_true_cold_miss():
    cache.clear()
    identity = {"project": "p", "metric": "latency"}
    pending = {
        "metric_name": "latency",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        result = read_or_schedule_exact_snapshot(
            "test-cache-probe",
            identity,
            refresh=False,
            pending_payload=pending,
            schedule_on_miss=False,
        )

    assert result["query_status"] == "pending"
    assert result["query_refreshing"] is False
    assert result["query_refresh_failed"] is False
    enqueue.assert_not_called()
    assert exact_refresh_state("test-cache-probe", identity) is None


@pytest.mark.unit
def test_observe_snapshot_survives_temporal_json_round_trip_and_poll_with_rows():
    """The worker's JSON identity must address the caller's original key.

    HTTP validation can leave datetime objects in graph filters, while the
    Temporal boundary carries the normalized identity as JSON strings.  A
    completed worker payload must therefore be visible to an ordinary poll
    made with the original typed request, including every graph point.
    """

    cache.clear()
    identity = {
        "project_id": "22222222-2222-4222-8222-222222222222",
        "filters": [
            _time_filter(
                datetime.fromisoformat("2026-07-01T00:00:00+00:00"),
                datetime.fromisoformat("2026-08-01T00:00:00+00:00"),
            )
        ],
        "interval": "day",
        "metric_id": "latency",
        "observe_type": "trace",
    }
    pending = {
        "metric_name": "latency",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        first = read_or_schedule_exact_snapshot(
            "observe-system-graph",
            identity,
            refresh=False,
            pending_payload=pending,
        )

    task_kwargs = enqueue.call_args.kwargs["kwargs"]
    wire_identity = json.loads(json.dumps(task_kwargs["identity"]))
    canonical_identity = normalize_exact_observe_identity(identity)
    assert wire_identity == canonical_identity
    assert snapshot_cache_key(
        "observe-system-graph", canonical_identity
    ) == snapshot_cache_key("observe-system-graph", wire_identity)
    assert first["query_status"] == "pending"

    points = [
        {
            "timestamp": "2026-07-31T00:00:00+00:00",
            "value": 1085.25,
            "primary_traffic": 14,
        }
    ]
    published = publish_exact_snapshot_for_refresh(
        "observe-system-graph",
        wire_identity,
        {
            "metric_name": "latency",
            "data": points,
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        },
        task_kwargs["refresh_token"],
    )
    assert published is not None

    polled = read_or_schedule_exact_snapshot(
        "observe-system-graph",
        identity,
        refresh=False,
        pending_payload=pending,
    )

    assert polled["data"] == points
    assert polled["query_complete"] is True
    assert polled["query_status"] == "complete"
    assert polled["query_sampled"] is False
    assert polled["query_cached"] is True
    assert polled["query_refreshing"] is False


@pytest.mark.unit
@override_settings(EXACT_AGGREGATION_TASK_QUEUE="exact_aggregation")
def test_repeated_observe_refresh_poll_keeps_worker_identity_until_publish():
    """Refresh polling must not outrun the worker's frozen cache identity."""

    cache.clear()
    identity = {
        "project_id": "22222222-2222-4222-8222-222222222222",
        "filters": [],
        "interval": "day",
        "metric_id": "latency",
        "observe_type": "trace",
    }
    pending = {
        "metric_name": "latency",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    def frozen_identity(end: str) -> dict:
        return {
            **identity,
            "filters": [
                {
                    "column_id": "created_at",
                    "filter_config": {
                        "col_type": "SYSTEM_METRIC",
                        "filter_type": "datetime",
                        "filter_op": "between",
                        "filter_value": ["2026-07-01T00:00:00Z", end],
                    },
                }
            ],
        }

    frozen_first = frozen_identity("2026-08-01T00:00:00Z")
    frozen_next = frozen_identity("2026-08-01T00:00:01Z")
    points = [
        {
            "timestamp": "2026-07-31T00:00:00+00:00",
            "value": 1085.25,
            "primary_traffic": 14,
        }
    ]

    with (
        patch(
            "tracer.services.exact_aggregation_cache.normalize_exact_observe_identity",
            side_effect=[frozen_first, frozen_next, frozen_next],
        ),
        patch(
            "tracer.tasks.exact_aggregation."
            "refresh_exact_aggregation_snapshot.apply_async"
        ) as enqueue,
    ):
        first = read_or_schedule_exact_snapshot(
            "observe-system-graph",
            identity,
            refresh=True,
            pending_payload=pending,
        )
        repeated_poll = read_or_schedule_exact_snapshot(
            "observe-system-graph",
            identity,
            refresh=True,
            pending_payload=pending,
        )

        assert first["query_status"] == "pending"
        assert repeated_poll["query_status"] == "pending"
        assert enqueue.call_count == 1
        first_task_kwargs = enqueue.call_args_list[0].kwargs["kwargs"]
        assert first_task_kwargs["identity"] == frozen_first

        published = publish_exact_snapshot_for_refresh(
            "observe-system-graph",
            frozen_first,
            {
                "metric_name": "latency",
                "data": points,
                "query_complete": True,
                "query_status": "complete",
                "query_sampled": False,
            },
            first_task_kwargs["refresh_token"],
        )
        assert published is not None
        finish_exact_refresh(
            "observe-system-graph",
            frozen_first,
            first_task_kwargs["refresh_token"],
            succeeded=True,
        )

        refreshing = read_or_schedule_exact_snapshot(
            "observe-system-graph",
            identity,
            refresh=True,
            pending_payload=pending,
        )

    assert enqueue.call_count == 2
    second_task_kwargs = enqueue.call_args_list[1].kwargs["kwargs"]
    assert second_task_kwargs["identity"] == frozen_next
    assert refreshing["data"] == points
    assert refreshing["query_status"] == "complete"
    assert refreshing["query_refreshing"] is True
    finish_exact_refresh(
        "observe-system-graph",
        frozen_next,
        second_task_kwargs["refresh_token"],
        succeeded=True,
    )


@pytest.mark.unit
def test_exact_system_graph_formats_nonempty_clickhouse_rows_without_loss():
    bucket = datetime.fromisoformat("2026-07-31T00:00:00+00:00")

    class Analytics:
        @staticmethod
        def execute(_query, _params, *, timeout_ms, settings):
            assert timeout_ms > 0
            assert settings["max_result_rows"] > 0
            return SimpleNamespace(
                data=[
                    {
                        "time_bucket": bucket,
                        "avg_latency": 1085.25,
                        "total_tokens": 42,
                        "avg_cost": 0.02,
                        "traffic_count": 14,
                        "prompt_tokens": 24,
                        "completion_tokens": 18,
                        "error_rate": 0,
                    }
                ],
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

    payload = read_exact_system_graph(
        analytics=Analytics(),
        project_id="22222222-2222-4222-8222-222222222222",
        filters=[
            _time_filter(
                datetime.fromisoformat("2026-07-30T00:00:00+00:00"),
                datetime.fromisoformat("2026-08-01T00:00:00+00:00"),
            )
        ],
        interval="day",
        metric_id="latency",
        observe_type="trace",
    )

    observed = next(point for point in payload["data"] if point["value"])
    assert observed == {
        "timestamp": bucket.isoformat(),
        "value": 1085.25,
        "primary_traffic": 14,
    }
    assert payload["query_rows_returned"] == 1
    assert payload["query_complete"] is True
    assert payload["query_sampled"] is False


@pytest.mark.unit
def test_dashboard_snapshot_poll_preserves_nested_metric_series_rows():
    """Snapshot decoration must not strip dashboard metric/series data."""

    cache.clear()
    identity = {
        "workspace_id": "33333333-3333-4333-8333-333333333333",
        "query_config": {
            "project_ids": ["22222222-2222-4222-8222-222222222222"],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "source": "traces",
                    "aggregation": "avg",
                }
            ],
        },
    }
    pending = {
        "metrics": [],
        "time_range": {
            "start": "2026-07-01T00:00:00+00:00",
            "end": "2026-08-01T00:00:00+00:00",
        },
        "granularity": "day",
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        read_or_schedule_exact_snapshot(
            "dashboard-query",
            identity,
            refresh=False,
            pending_payload=pending,
        )
    task_kwargs = enqueue.call_args.kwargs["kwargs"]
    point = {"timestamp": "2026-07-31T00:00:00+00:00", "value": 1085.25}
    metric = {
        "id": "latency",
        "name": "Latency",
        "aggregation": "avg",
        "unit": "ms",
        "series": [{"name": "total", "data": [point]}],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    published = publish_exact_snapshot_for_refresh(
        "dashboard-query",
        task_kwargs["identity"],
        {
            "metrics": [metric],
            "time_range": pending["time_range"],
            "granularity": "day",
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        },
        task_kwargs["refresh_token"],
    )
    assert published is not None

    polled = read_or_schedule_exact_snapshot(
        "dashboard-query",
        identity,
        refresh=False,
        pending_payload=pending,
    )

    assert polled["metrics"] == [metric]
    assert polled["metrics"][0]["series"][0]["data"] == [point]
    assert polled["query_complete"] is True
    assert polled["query_cached"] is True


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("semantics", [None, "latest-per-bucket-v1"])
@pytest.mark.parametrize(
    "namespace",
    [
        "dashboard-query",
        GROUPED_FILTER_DASHBOARD_NAMESPACE,
        SOURCE_SCOPED_DASHBOARD_NAMESPACE,
        ORDERED_DASHBOARD_NAMESPACE,
    ],
)
def test_new_worker_preserves_legacy_eval_snapshot(namespace, semantics):
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    identity = {
        "workspace_id": "workspace",
        "query_config": {"metrics": [{"type": "eval_metric", "source": "traces"}]},
    }
    if semantics is not None:
        identity["eval_snapshot_semantics"] = semantics
    payload = {
        "metrics": [],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    publish_exact_snapshot(namespace, identity, payload)
    before = read_exact_snapshot(namespace, identity)
    assert before is not None
    token = begin_exact_refresh(namespace, identity)
    assert token
    with (
        patch.object(
            task_module, "_load_exact_payload", return_value={**payload, "revision": 2}
        ) as compute,
        patch.object(
            task_module,
            "publish_exact_snapshot_for_refresh",
            wraps=publish_exact_snapshot_for_refresh,
        ) as publish,
    ):
        task_module.refresh_exact_aggregation_snapshot.run_sync(
            namespace=namespace, identity=identity, refresh_token=token
        )
    compute.assert_not_called()
    publish.assert_not_called()
    assert read_exact_snapshot(namespace, identity) == before
    assert not refresh_claim_is_current(namespace, identity, token)


@pytest.mark.unit
def test_eval_usage_chart_and_logs_pages_publish_and_poll_independently():
    """A chart probe must never satisfy a differently-sized logs page.

    Eval Usage returns aggregates and one requested table page in the same
    envelope.  ``page`` and ``page_size`` are consequently stable semantic
    identity fields, not incidental polling fields.
    """

    cache.clear()
    common = {
        "organization_id": "11111111-1111-4111-8111-111111111111",
        "workspace_id": "33333333-3333-4333-8333-333333333333",
        "template_id": "44444444-4444-4444-8444-444444444444",
        "period": "30d",
        "start_date": None,
        "end_date": None,
    }
    chart_identity = {**common, "page": 0, "page_size": 1}
    logs_identity = {**common, "page": 0, "page_size": 25}

    def pending(identity):
        return {
            "template_id": identity["template_id"],
            "is_composite": False,
            "completeness": "pending",
            "unavailable_fields": [],
            "stats": {
                "total_runs": 0,
                "runs_period": 0,
                "success_count": 0,
                "error_count": 0,
                "pass_rate": 0.0,
            },
            "chart": [],
            "table": [],
            "logs": {
                "total": 0,
                "page": identity["page"],
                "page_size": identity["page_size"],
            },
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
        }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        read_or_schedule_exact_snapshot(
            "eval-usage",
            chart_identity,
            refresh=False,
            pending_payload=pending(chart_identity),
        )
        read_or_schedule_exact_snapshot(
            "eval-usage",
            logs_identity,
            refresh=False,
            pending_payload=pending(logs_identity),
        )

    assert enqueue.call_count == 2
    chart_task = enqueue.call_args_list[0].kwargs["kwargs"]
    logs_task = enqueue.call_args_list[1].kwargs["kwargs"]
    assert snapshot_cache_key(
        "eval-usage", chart_task["identity"]
    ) != snapshot_cache_key("eval-usage", logs_task["identity"])

    def complete(identity, table):
        return {
            **pending(identity),
            "completeness": "complete",
            "stats": {
                "total_runs": 24,
                "runs_period": 24,
                "success_count": 24,
                "error_count": 0,
                "pass_rate": 100.0,
            },
            "chart": [{"timestamp": "2026-07-31T00:00:00+00:00", "calls": 24}],
            "table": table,
            "logs": {
                "total": 24,
                "page": identity["page"],
                "page_size": identity["page_size"],
            },
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }

    chart_row = {"row_id": "chart-probe-row"}
    log_rows = [{"row_id": f"log-row-{index}"} for index in range(24)]
    assert publish_exact_snapshot_for_refresh(
        "eval-usage",
        chart_task["identity"],
        complete(chart_identity, [chart_row]),
        chart_task["refresh_token"],
    )
    assert publish_exact_snapshot_for_refresh(
        "eval-usage",
        logs_task["identity"],
        complete(logs_identity, log_rows),
        logs_task["refresh_token"],
    )

    chart_poll = read_or_schedule_exact_snapshot(
        "eval-usage",
        chart_identity,
        refresh=False,
        pending_payload=pending(chart_identity),
    )
    logs_poll = read_or_schedule_exact_snapshot(
        "eval-usage",
        logs_identity,
        refresh=False,
        pending_payload=pending(logs_identity),
    )

    assert chart_poll["table"] == [chart_row]
    assert chart_poll["logs"] == {"total": 24, "page": 0, "page_size": 1}
    assert logs_poll["table"] == log_rows
    assert logs_poll["logs"] == {"total": 24, "page": 0, "page_size": 25}
    assert chart_poll["stats"] == logs_poll["stats"]
    assert chart_poll["chart"] == logs_poll["chart"]


@pytest.mark.unit
def test_concurrent_cold_requests_enqueue_only_one_refresh():
    cache.clear()
    identity = {"project": "p", "metric": "cost"}
    pending = {
        "metric_name": "cost",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(
                pool.map(
                    lambda _index: read_or_schedule_exact_snapshot(
                        "test-concurrent",
                        identity,
                        refresh=False,
                        pending_payload=pending,
                    ),
                    range(16),
                )
            )

    assert enqueue.call_count == 1
    assert all(result["query_status"] == "pending" for result in results)
    assert all(result["query_refreshing"] is True for result in results)


@pytest.mark.unit
def test_poll_racing_with_publish_serves_snapshot_instead_of_failure():
    """A publish between a losing poll's two re-reads is never a failure.

    The poll cannot claim the refresh because the worker holds it. The worker
    then publishes (snapshot written, state and lock cleared in one fenced
    step) while the poll settles its response.
    """

    from tracer.services import exact_aggregation_cache as cache_module

    cache.clear()
    namespace = "test-publish-race"
    identity = {"project": "p", "metric": "usage"}
    pending = {
        "metric_name": "usage",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }
    complete = {
        "metric_name": "usage",
        "data": [{"value": 2}],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        first = read_or_schedule_exact_snapshot(
            namespace, identity, refresh=False, pending_payload=pending
        )
    token = enqueue.call_args.kwargs["kwargs"]["refresh_token"]
    assert first["query_refreshing"] is True
    assert cache_module.activate_exact_refresh(namespace, identity, token)

    # A read made while the worker runs, before it publishes, is pending.
    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue_before_publish:
        before_publish = read_or_schedule_exact_snapshot(
            namespace, identity, refresh=False, pending_payload=pending
        )
    enqueue_before_publish.assert_not_called()
    assert before_publish["query_status"] == "pending"
    assert before_publish["query_refreshing"] is True
    assert before_publish["query_refresh_failed"] is False

    real_begin = cache_module.begin_exact_refresh
    real_state = cache_module.exact_refresh_state
    claim_attempted = False
    published = False

    def begin_then_lose(*args, **kwargs):
        nonlocal claim_attempted
        result = real_begin(*args, **kwargs)
        claim_attempted = True
        return result

    def state_with_publish_first(*args, **kwargs):
        # The worker publishes at the first state read after the poll lost
        # the claim, so the publish lands between the poll's two re-reads.
        nonlocal published
        if claim_attempted and not published:
            published = True
            assert publish_exact_snapshot_for_refresh(
                namespace, identity, complete, token
            )
            finish_exact_refresh(namespace, identity, token, succeeded=True)
        return real_state(*args, **kwargs)

    with (
        patch(
            "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
        ) as enqueue_during_publish,
        patch.object(cache_module, "begin_exact_refresh", begin_then_lose),
        patch.object(cache_module, "exact_refresh_state", state_with_publish_first),
    ):
        polled = read_or_schedule_exact_snapshot(
            namespace, identity, refresh=False, pending_payload=pending
        )

    assert published is True
    enqueue_during_publish.assert_not_called()
    assert polled["query_status"] == "complete"
    assert polled["data"] == [{"value": 2}]
    assert polled["query_refresh_failed"] is False
    assert exact_refresh_state(namespace, identity) is None


@pytest.mark.unit
def test_warm_poll_racing_with_publish_never_settles_on_the_older_snapshot():
    """A refresh publishing during a warm poll's first reads is not missed.

    With an older snapshot cached and a refresh running, the poll reads the
    refresh state and the snapshot. If the publish lands between them, the
    poll must serve the new snapshot or keep the refresh running, never the
    older snapshot marked as no longer refreshing.
    """

    from tracer.services import exact_aggregation_cache as cache_module

    cache.clear()
    namespace = "test-warm-publish-race"
    identity = {"project": "p", "metric": "usage"}
    pending = {
        "metric_name": "usage",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    def complete(value):
        return {
            "metric_name": "usage",
            "data": [{"value": value}],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }

    publish_exact_snapshot(namespace, identity, complete(1))
    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        refreshing = read_or_schedule_exact_snapshot(
            namespace, identity, refresh=True, pending_payload=pending
        )
    token = enqueue.call_args.kwargs["kwargs"]["refresh_token"]
    assert refreshing["data"] == [{"value": 1}]
    assert refreshing["query_refreshing"] is True
    assert cache_module.activate_exact_refresh(namespace, identity, token)

    real_state = cache_module.exact_refresh_state
    published = False

    def state_with_publish_first(*args, **kwargs):
        # The worker publishes at the poll's first state read, so the publish
        # lands between the poll's state and snapshot reads.
        nonlocal published
        if not published:
            published = True
            assert publish_exact_snapshot_for_refresh(
                namespace, identity, complete(2), token
            )
            finish_exact_refresh(namespace, identity, token, succeeded=True)
        return real_state(*args, **kwargs)

    with patch.object(cache_module, "exact_refresh_state", state_with_publish_first):
        polled = read_or_schedule_exact_snapshot(
            namespace, identity, refresh=False, pending_payload=pending
        )

    assert published is True
    assert polled["data"] == [{"value": 2}]
    assert polled["query_refreshing"] is False
    assert polled["query_refresh_failed"] is False


@pytest.mark.unit
@override_settings(EXACT_AGGREGATION_TASK_QUEUE="exact_aggregation")
def test_distinct_exact_identities_enqueue_independently_on_admitted_queue():
    """The worker queue, rather than identity coalescing, serializes unique reads."""

    cache.clear()
    pending = {
        "metric_name": "cost",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }
    identities = [
        {"project": "p", "metric": "cost"},
        {"project": "p", "metric": "latency"},
    ]

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        for identity in identities:
            read_or_schedule_exact_snapshot(
                "test-distinct",
                identity,
                refresh=False,
                pending_payload=pending,
            )

    assert enqueue.call_count == 2
    assert {call.kwargs["queue"] for call in enqueue.call_args_list} == {
        "exact_aggregation"
    }
    assert len({call.kwargs["task_id"] for call in enqueue.call_args_list}) == len(
        identities
    )


@pytest.mark.unit
@override_settings(EXACT_AGGREGATION_TASK_QUEUE="tasks_xl")
def test_exact_refresh_defaults_to_existing_xl_queue_without_dedicated_worker():
    cache.clear()
    pending = {
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        read_or_schedule_exact_snapshot(
            "test-default-queue",
            {"project": "p", "metric": "cost"},
            refresh=False,
            pending_payload=pending,
        )

    assert enqueue.call_args.kwargs["queue"] == "tasks_xl"


@pytest.mark.unit
@pytest.mark.parametrize(
    "namespace",
    [
        "dashboard-query-selection-order-v1",
        "dashboard-query-source-scoped-v1",
        "dashboard-query-filter-groups-v1",
    ],
)
@override_settings(
    EXACT_AGGREGATION_TASK_QUEUE="exact_aggregation",
    DASHBOARD_V1_REFRESH_WORKERS_READY=False,
)
def test_versioned_dashboard_refresh_waits_for_compatible_workers(namespace):
    from tracer.tasks.exact_aggregation import refresh_exact_aggregation_snapshot

    cache.clear()
    identity = {"workspace_id": "w", "query_config": {}}
    with patch.object(refresh_exact_aggregation_snapshot, "apply_async") as enqueue:
        result = read_or_schedule_exact_snapshot(
            namespace,
            identity,
            refresh=True,
            pending_payload={"query_status": "pending"},
        )

    enqueue.assert_not_called()
    assert exact_refresh_state(namespace, identity) is None
    assert result["query_refreshing"] is False
    assert result["query_refresh_failed"] is True


@pytest.mark.unit
@override_settings(EXACT_AGGREGATION_TASK_QUEUE="typo_unpolled_queue")
def test_invalid_exact_refresh_queue_fails_closed_without_claim_or_dispatch():
    from tracer.services import exact_aggregation_cache as cache_module

    cache.clear()
    identity = {"project": "p", "metric": "cost"}
    pending = {
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        result = read_or_schedule_exact_snapshot(
            "test-invalid-queue",
            identity,
            refresh=True,
            pending_payload=pending,
        )

    enqueue.assert_not_called()
    assert result["query_refresh_failed"] is True
    assert result["query_refreshing"] is False
    assert (
        cache.get(cache_module._refresh_lock_key("test-invalid-queue", identity))
        is None
    )


@pytest.mark.unit
def test_partial_fallback_claim_write_releases_only_its_own_lock(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    class StateWriteFailsCache:
        def __init__(self):
            self.values = {}

        def add(self, key, value, *, timeout):
            del timeout
            if key in self.values:
                return False
            self.values[key] = value
            return True

        def set(self, key, value, *, timeout):
            del value, timeout
            if key.endswith(":refresh-state"):
                raise RuntimeError("state cache unavailable")

        def get(self, key):
            return self.values.get(key)

        def delete(self, key):
            self.values.pop(key, None)

    failing_cache = StateWriteFailsCache()
    monkeypatch.setattr(cache_module, "cache", failing_cache)
    identity = {"project": "p", "metric": "latency"}

    assert cache_module.begin_exact_refresh("partial-claim", identity) is None
    assert failing_cache.values == {}


@pytest.mark.unit
def test_partial_fallback_claim_cleanup_never_deletes_replacement_owner(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    class ReplacementWinsCache:
        def __init__(self):
            self.values = {}
            self.deleted = []
            self.lock_key = None

        def add(self, key, value, *, timeout):
            del timeout
            self.lock_key = key
            self.values[key] = value
            return True

        def set(self, key, value, *, timeout):
            del key, value, timeout
            # Model the original lease expiring while the state backend fails,
            # followed by a different process claiming the same identity.
            self.values[self.lock_key] = "replacement-token"
            raise RuntimeError("state cache unavailable")

        def get(self, key):
            return self.values.get(key)

        def delete(self, key):
            self.deleted.append(key)
            self.values.pop(key, None)

    racing_cache = ReplacementWinsCache()
    monkeypatch.setattr(cache_module, "cache", racing_cache)

    assert (
        cache_module.begin_exact_refresh(
            "replacement-race",
            {"project": "p", "metric": "traffic"},
        )
        is None
    )
    assert racing_cache.values[racing_cache.lock_key] == "replacement-token"
    assert racing_cache.deleted == []


@pytest.mark.unit
def test_redis_refresh_claim_creates_lock_and_state_in_one_lua_operation(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    captured = {}

    class RawClient:
        def eval(self, *args):
            captured["args"] = args
            return 1

    class RedisAdapter:
        def get_client(self, *, write):
            assert write is True
            return RawClient()

        def make_key(self, key):
            return f"redis:{key}"

        def encode(self, value):
            return value

    monkeypatch.setattr(
        cache_module,
        "_redis_cache_client",
        lambda: RedisAdapter(),
    )

    token = cache_module.begin_exact_refresh(
        "redis-atomic-claim",
        {"project": "p", "metric": "traffic"},
    )

    assert token
    script, key_count, lock_key, state_key, encoded_token, state, ttl_ms = captured[
        "args"
    ]
    assert script == cache_module._REDIS_ATOMIC_REFRESH_CLAIM_SCRIPT
    assert key_count == 2
    assert lock_key.endswith(":refresh-lock")
    assert state_key.endswith(":refresh-state")
    assert encoded_token == token
    assert state == {"status": "running", "token": token, "phase": "dispatch"}
    assert ttl_ms == cache_module._refresh_dispatch_seconds() * 1000


@pytest.mark.unit
def test_redis_refresh_claim_recovers_after_post_success_response_failure(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    class RawClient:
        def __init__(self):
            self.values = {}
            self.claim_calls = 0

        def eval(self, script, key_count, *parts):
            assert script == cache_module._REDIS_ATOMIC_REFRESH_CLAIM_SCRIPT
            assert key_count == 2
            lock_key, state_key, token, state, _ttl_ms = parts
            self.values[lock_key] = token
            self.values[state_key] = state
            self.claim_calls += 1
            raise ConnectionError("response lost after Redis committed")

        def mget(self, *keys):
            return [self.values.get(key) for key in keys]

    class RedisAdapter:
        def __init__(self):
            self.raw = RawClient()

        def get_client(self, *, write):
            assert write is True
            return self.raw

        @staticmethod
        def make_key(key):
            return f"redis:{key}"

        @staticmethod
        def encode(value):
            return value

    adapter = RedisAdapter()
    monkeypatch.setattr(cache_module, "_redis_cache_client", lambda: adapter)

    token = cache_module.begin_exact_refresh(
        "redis-post-success",
        {"project": "p", "metric": "traffic"},
    )

    assert token
    assert adapter.raw.claim_calls == 1
    assert sorted(adapter.raw.values.values(), key=str) == sorted(
        [
            token,
            {"status": "running", "token": token, "phase": "dispatch"},
        ],
        key=str,
    )


@pytest.mark.unit
def test_redis_refresh_claim_fenced_cleanup_removes_partial_ambiguous_write(
    monkeypatch,
):
    from tracer.services import exact_aggregation_cache as cache_module

    class RawClient:
        def __init__(self):
            self.values = {}
            self.scripts = []

        def eval(self, script, key_count, *parts):
            self.scripts.append(script)
            assert key_count == 2
            lock_key, state_key = parts[:2]
            if script == cache_module._REDIS_ATOMIC_REFRESH_CLAIM_SCRIPT:
                token, _state, _ttl_ms = parts[2:]
                self.values[lock_key] = token
                raise ConnectionError("state write failed after lock write")
            assert script == cache_module._REDIS_FENCED_ROLLBACK_REFRESH_CLAIM_SCRIPT
            token, state = parts[2:]
            if self.values.get(state_key) == state:
                self.values.pop(state_key, None)
            if self.values.get(lock_key) == token:
                self.values.pop(lock_key, None)
            return 1

        def mget(self, *keys):
            return [self.values.get(key) for key in keys]

    class RedisAdapter:
        def __init__(self):
            self.raw = RawClient()

        def get_client(self, *, write):
            assert write is True
            return self.raw

        @staticmethod
        def make_key(key):
            return f"redis:{key}"

        @staticmethod
        def encode(value):
            return value

    adapter = RedisAdapter()
    monkeypatch.setattr(cache_module, "_redis_cache_client", lambda: adapter)

    token = cache_module.begin_exact_refresh(
        "redis-partial-ambiguous",
        {"project": "p", "metric": "traffic"},
    )

    assert token is None
    assert adapter.raw.values == {}
    assert adapter.raw.scripts == [
        cache_module._REDIS_ATOMIC_REFRESH_CLAIM_SCRIPT,
        cache_module._REDIS_FENCED_ROLLBACK_REFRESH_CLAIM_SCRIPT,
    ]


@pytest.mark.unit
def test_redis_refresh_claim_fenced_cleanup_preserves_replacement_owner(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    replacement_token = "replacement-token"

    class RawClient:
        def __init__(self):
            self.values = {}

        def eval(self, script, key_count, *parts):
            assert key_count == 2
            lock_key, state_key = parts[:2]
            if script == cache_module._REDIS_ATOMIC_REFRESH_CLAIM_SCRIPT:
                token, _state, _ttl_ms = parts[2:]
                self.values[lock_key] = token
                raise ConnectionError("state write failed after lock write")
            assert script == cache_module._REDIS_FENCED_ROLLBACK_REFRESH_CLAIM_SCRIPT
            token, state = parts[2:]
            if self.values.get(state_key) == state:
                self.values.pop(state_key, None)
            if self.values.get(lock_key) == token:
                self.values.pop(lock_key, None)
            return 0

        def mget(self, *keys):
            observed = [self.values.get(key) for key in keys]
            # The old lease expires and a replacement wins after readback but
            # before rollback. The Lua value fence must preserve its lock.
            self.values[keys[0]] = replacement_token
            return observed

    class RedisAdapter:
        def __init__(self):
            self.raw = RawClient()

        def get_client(self, *, write):
            assert write is True
            return self.raw

        @staticmethod
        def make_key(key):
            return f"redis:{key}"

        @staticmethod
        def encode(value):
            return value

    adapter = RedisAdapter()
    monkeypatch.setattr(cache_module, "_redis_cache_client", lambda: adapter)

    token = cache_module.begin_exact_refresh(
        "redis-replacement-race",
        {"project": "p", "metric": "traffic"},
    )

    assert token is None
    assert list(adapter.raw.values.values()) == [replacement_token]


@pytest.mark.unit
def test_redis_refresh_claim_readback_outage_leaves_bounded_claim(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    class RawClient:
        def __init__(self):
            self.values = {}
            self.ttl_ms = None

        def eval(self, script, key_count, *parts):
            assert script == cache_module._REDIS_ATOMIC_REFRESH_CLAIM_SCRIPT
            assert key_count == 2
            lock_key, state_key, token, state, self.ttl_ms = parts
            self.values[lock_key] = token
            self.values[state_key] = state
            raise ConnectionError("response lost after Redis committed")

        def mget(self, *_keys):
            raise ConnectionError("Redis still unavailable")

    class RedisAdapter:
        def __init__(self):
            self.raw = RawClient()

        def get_client(self, *, write):
            assert write is True
            return self.raw

        @staticmethod
        def make_key(key):
            return f"redis:{key}"

        @staticmethod
        def encode(value):
            return value

    adapter = RedisAdapter()
    monkeypatch.setattr(cache_module, "_redis_cache_client", lambda: adapter)

    token = cache_module.begin_exact_refresh(
        "redis-readback-outage",
        {"project": "p", "metric": "traffic"},
    )

    assert token is None
    assert len(adapter.raw.values) == 2
    assert adapter.raw.ttl_ms == cache_module._refresh_dispatch_seconds() * 1000


@pytest.mark.unit
def test_refresh_claim_uses_queue_dispatch_lease_then_activity_promotes_it(
    monkeypatch,
):
    """Only an activity that actually starts may hold the running lease."""

    from tracer.services import exact_aggregation_cache as cache_module

    class RecordingCache:
        def __init__(self):
            self.values = {}
            self.timeouts = []

        def add(self, key, value, *, timeout):
            if key in self.values:
                return False
            self.values[key] = value
            self.timeouts.append(("add", key, timeout))
            return True

        def set(self, key, value, *, timeout):
            self.values[key] = value
            self.timeouts.append(("set", key, timeout))

        def get(self, key):
            return self.values.get(key)

    recording_cache = RecordingCache()
    monkeypatch.setattr(cache_module, "cache", recording_cache)
    dispatch_seconds = 13 * 60 * 60
    running_seconds = EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS + 5 * 60
    monkeypatch.setattr(
        cache_module,
        "_refresh_dispatch_seconds",
        lambda: dispatch_seconds,
    )
    monkeypatch.setattr(
        cache_module,
        "_refresh_lock_seconds",
        lambda: running_seconds,
    )
    identity = {"project": "p", "metric": "latency"}

    token = cache_module.begin_exact_refresh("observe-lease-test", identity)

    assert token
    assert [timeout for _op, _key, timeout in recording_cache.timeouts] == [
        dispatch_seconds,
        dispatch_seconds,
    ]
    assert cache_module.activate_exact_refresh("observe-lease-test", identity, token)
    assert [timeout for _op, _key, timeout in recording_cache.timeouts[-2:]] == [
        running_seconds,
        running_seconds,
    ]


@pytest.mark.unit
def test_exact_refresh_lease_settings_cannot_undercut_temporal_timeouts(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    monkeypatch.setattr(
        cache_module.settings,
        "EXACT_AGGREGATION_REFRESH_DISPATCH_SECONDS",
        10 * 60,
        raising=False,
    )
    monkeypatch.setattr(
        cache_module.settings,
        "EXACT_AGGREGATION_REFRESH_LOCK_SECONDS",
        EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS,
        raising=False,
    )

    assert (
        cache_module._refresh_dispatch_seconds()
        > EXACT_AGGREGATION_SCHEDULE_TO_START_TIMEOUT_SECONDS
    )
    assert (
        cache_module._refresh_lock_seconds()
        > EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS
    )


@pytest.mark.unit
def test_dispatch_lease_survives_queue_delay_then_promotes_to_running(monkeypatch):
    """A healthy exact queue backlog must not expire the pre-start claim."""

    from tracer.services import exact_aggregation_cache as cache_module

    class ExpiringCache:
        def __init__(self):
            self.now = 0
            self.values = {}

        def _live_value(self, key):
            stored = self.values.get(key)
            if stored is None:
                return None
            value, expires_at = stored
            if expires_at is not None and expires_at <= self.now:
                self.values.pop(key, None)
                return None
            return value

        def add(self, key, value, *, timeout):
            if self._live_value(key) is not None:
                return False
            self.set(key, value, timeout=timeout)
            return True

        def set(self, key, value, *, timeout):
            expires_at = None if timeout is None else self.now + timeout
            self.values[key] = (value, expires_at)

        def get(self, key):
            return self._live_value(key)

        def delete(self, key):
            self.values.pop(key, None)

        def advance(self, seconds):
            self.now += seconds

    expiring_cache = ExpiringCache()
    monkeypatch.setattr(cache_module, "cache", expiring_cache)
    dispatch_seconds = 13 * 60 * 60
    running_seconds = EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS + 5 * 60
    monkeypatch.setattr(
        cache_module,
        "_refresh_dispatch_seconds",
        lambda: dispatch_seconds,
    )
    monkeypatch.setattr(
        cache_module,
        "_refresh_lock_seconds",
        lambda: running_seconds,
    )
    namespace = "observe-delayed-start"
    identity = {"project": "p", "metric": "latency"}

    token = cache_module.begin_exact_refresh(namespace, identity)
    assert token
    assert cache_module.record_exact_refresh_dispatch(
        namespace,
        identity,
        token,
        "task-exact-delayed",
    )

    # More than ten minutes, and nearly the full Temporal schedule-to-start
    # window, remains a valid queued claim.
    expiring_cache.advance(11 * 60 * 60)
    assert cache_module.activate_exact_refresh(namespace, identity, token)

    # Promotion owns an independent lease longer than the activity timeout.
    expiring_cache.advance(EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS)
    assert cache_module.refresh_claim_is_current(namespace, identity, token)


@pytest.mark.unit
def test_expired_dispatch_replacement_fences_the_delayed_old_activity(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    class ExpiringCache:
        def __init__(self):
            self.now = 0
            self.values = {}

        def _live_value(self, key):
            stored = self.values.get(key)
            if stored is None:
                return None
            value, expires_at = stored
            if expires_at <= self.now:
                self.values.pop(key, None)
                return None
            return value

        def add(self, key, value, *, timeout):
            if self._live_value(key) is not None:
                return False
            self.set(key, value, timeout=timeout)
            return True

        def set(self, key, value, *, timeout):
            self.values[key] = (value, self.now + timeout)

        def get(self, key):
            return self._live_value(key)

        def delete(self, key):
            self.values.pop(key, None)

        def advance(self, seconds):
            self.now += seconds

    expiring_cache = ExpiringCache()
    monkeypatch.setattr(cache_module, "cache", expiring_cache)
    monkeypatch.setattr(cache_module, "_refresh_dispatch_seconds", lambda: 600)
    monkeypatch.setattr(cache_module, "_refresh_lock_seconds", lambda: 3600)
    namespace = "observe-expired-fence"
    identity = {"project": "p", "metric": "traffic"}

    old_token = cache_module.begin_exact_refresh(namespace, identity)
    assert old_token
    expiring_cache.advance(601)
    new_token = cache_module.begin_exact_refresh(namespace, identity)

    assert new_token and new_token != old_token
    assert cache_module.activate_exact_refresh(namespace, identity, old_token) is False
    assert cache_module.activate_exact_refresh(namespace, identity, new_token) is True
    assert cache_module.refresh_claim_is_current(namespace, identity, new_token)


@pytest.mark.unit
def test_running_lease_margin_prevents_timeout_overlap_and_fences_old_token(
    monkeypatch,
):
    """No replacement is admitted while a timed-out sync query may unwind."""

    from tracer.services import exact_aggregation_cache as cache_module

    class ExpiringCache:
        def __init__(self):
            self.now = 0
            self.values = {}

        def _live_value(self, key):
            stored = self.values.get(key)
            if stored is None:
                return None
            value, expires_at = stored
            if expires_at is not None and expires_at <= self.now:
                self.values.pop(key, None)
                return None
            return value

        def add(self, key, value, *, timeout):
            if self._live_value(key) is not None:
                return False
            self.set(key, value, timeout=timeout)
            return True

        def set(self, key, value, *, timeout):
            self.values[key] = (value, self.now + timeout)

        def get(self, key):
            return self._live_value(key)

        def delete(self, key):
            self.values.pop(key, None)

        def advance(self, seconds):
            self.now += seconds

    expiring_cache = ExpiringCache()
    running_seconds = EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS + 5 * 60
    monkeypatch.setattr(cache_module, "cache", expiring_cache)
    monkeypatch.setattr(
        cache_module,
        "_refresh_dispatch_seconds",
        lambda: 13 * 60 * 60,
    )
    monkeypatch.setattr(
        cache_module,
        "_refresh_lock_seconds",
        lambda: running_seconds,
    )
    namespace = "observe-running-timeout-fence"
    identity = {"project": "p", "metric": "traffic"}

    old_token = cache_module.begin_exact_refresh(namespace, identity)
    assert old_token
    assert cache_module.activate_exact_refresh(namespace, identity, old_token)

    expiring_cache.advance(EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS)
    assert cache_module.refresh_claim_is_current(namespace, identity, old_token)
    assert cache_module.begin_exact_refresh(namespace, identity) is None

    expiring_cache.advance(5 * 60 + 1)
    new_token = cache_module.begin_exact_refresh(namespace, identity)
    assert new_token and new_token != old_token
    assert cache_module.activate_exact_refresh(namespace, identity, old_token) is False
    cache_module.finish_exact_refresh(
        namespace,
        identity,
        old_token,
        succeeded=False,
    )
    assert cache_module.refresh_claim_is_current(namespace, identity, new_token)


@pytest.mark.unit
def test_running_lease_keepalive_covers_the_actual_sync_query_lifetime(monkeypatch):
    """A timed-out wrapper cannot outlive the lease protecting its CH thread."""

    from tracer.tasks import exact_aggregation as task_module

    renewals = []

    class StopAfterTwoRenewals:
        def wait(self, timeout):
            assert timeout == task_module.EXACT_AGGREGATION_LEASE_RENEW_INTERVAL_SECONDS
            return len(renewals) >= 2

    monkeypatch.setattr(
        task_module,
        "activate_exact_refresh",
        lambda namespace, identity, token: (
            renewals.append((namespace, identity, token)) or True
        ),
    )

    task_module._renew_exact_refresh_lease_until_stopped(
        namespace="observe-sync-overrun",
        identity={"project": "p", "metric": "traffic"},
        refresh_token="current-token",
        stop_event=StopAfterTwoRenewals(),
    )

    assert renewals == [
        (
            "observe-sync-overrun",
            {"project": "p", "metric": "traffic"},
            "current-token",
        ),
        (
            "observe-sync-overrun",
            {"project": "p", "metric": "traffic"},
            "current-token",
        ),
    ]


@pytest.mark.unit
@pytest.mark.django_db
def test_keeper_start_failure_still_releases_the_fenced_refresh_claim(monkeypatch):
    from tracer.tasks import exact_aggregation as task_module

    finished = []

    class ThreadThatCannotStart:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            raise RuntimeError("thread unavailable")

        def join(self, *, timeout):
            pytest.fail(f"an unstarted keeper must not be joined ({timeout=})")

    monkeypatch.setattr(task_module, "Thread", ThreadThatCannotStart)
    monkeypatch.setattr(task_module, "Event", lambda: SimpleNamespace(set=lambda: None))
    monkeypatch.setattr(task_module, "start_exact_refresh", lambda *_args: "started")
    monkeypatch.setattr(
        task_module,
        "finish_exact_refresh",
        lambda namespace, identity, token, *, succeeded: finished.append(
            (namespace, identity, token, succeeded)
        ),
    )

    with pytest.raises(RuntimeError, match="exact aggregation refresh failed"):
        task_module.refresh_exact_aggregation_snapshot.run_sync(
            namespace="observe-keeper-start-failure",
            identity={"project": "p", "metric": "traffic"},
            refresh_token="current-token",
        )

    assert finished == [
        (
            "observe-keeper-start-failure",
            {"project": "p", "metric": "traffic"},
            "current-token",
            False,
        )
    ]


@pytest.mark.unit
def test_terminal_dispatch_is_replaced_immediately_from_temporal_evidence():
    """An incompatible worker failure need not wait for lease expiry."""

    from tracer.tasks.exact_aggregation import refresh_exact_aggregation_snapshot

    cache.clear()
    namespace = "observe-terminal-dispatch"
    identity = {"project": "p", "metric": "traffic"}
    pending = {
        "metric_name": "traffic",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }
    with (
        patch.object(
            refresh_exact_aggregation_snapshot,
            "apply_async",
            side_effect=[
                SimpleNamespace(id="task-exact-old"),
                SimpleNamespace(id="task-exact-new"),
            ],
        ) as enqueue,
        patch(
            "tfc.temporal.common.client.get_workflow_status_sync",
            return_value={"status": "3", "status_name": "FAILED"},
        ) as workflow_status,
    ):
        first = read_or_schedule_exact_snapshot(
            namespace,
            identity,
            refresh=False,
            pending_payload=pending,
        )
        first_token = enqueue.call_args.kwargs["kwargs"]["refresh_token"]
        second = read_or_schedule_exact_snapshot(
            namespace,
            identity,
            refresh=False,
            pending_payload=pending,
        )
        second_token = enqueue.call_args.kwargs["kwargs"]["refresh_token"]

    assert first["query_refreshing"] is True
    assert second["query_refreshing"] is True
    assert enqueue.call_count == 2
    assert first_token != second_token
    workflow_status.assert_called_once_with(
        "task-exact-old",
        timeout_seconds=0.5,
    )
    assert refresh_claim_is_current(namespace, identity, first_token) is False
    assert refresh_claim_is_current(namespace, identity, second_token) is True


@pytest.mark.unit
def test_running_dispatch_is_not_replaced_by_poll_reconciliation():
    from tracer.tasks.exact_aggregation import refresh_exact_aggregation_snapshot

    cache.clear()
    namespace = "observe-running-dispatch"
    identity = {"project": "p", "metric": "traffic"}
    pending = {
        "metric_name": "traffic",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }
    with (
        patch.object(
            refresh_exact_aggregation_snapshot,
            "apply_async",
            return_value=SimpleNamespace(id="task-exact-running"),
        ) as enqueue,
        patch(
            "tfc.temporal.common.client.get_workflow_status_sync",
            return_value={"status": "1", "status_name": "RUNNING"},
        ) as workflow_status,
    ):
        read_or_schedule_exact_snapshot(
            namespace,
            identity,
            refresh=False,
            pending_payload=pending,
        )
        token = enqueue.call_args.kwargs["kwargs"]["refresh_token"]
        polled = read_or_schedule_exact_snapshot(
            namespace,
            identity,
            refresh=False,
            pending_payload=pending,
        )

    assert enqueue.call_count == 1
    workflow_status.assert_called_once_with(
        "task-exact-running",
        timeout_seconds=0.5,
    )
    assert polled["query_refreshing"] is True
    assert refresh_claim_is_current(namespace, identity, token) is True


@pytest.mark.unit
def test_terminal_status_racing_with_activity_promotion_cannot_clear_running_claim():
    from tracer.services import exact_aggregation_cache as cache_module
    from tracer.tasks.exact_aggregation import refresh_exact_aggregation_snapshot

    cache.clear()
    namespace = "observe-promotion-race"
    identity = {"project": "p", "metric": "traffic"}
    pending = {
        "metric_name": "traffic",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }
    with patch.object(
        refresh_exact_aggregation_snapshot,
        "apply_async",
        return_value=SimpleNamespace(id="task-exact-race"),
    ) as enqueue:
        read_or_schedule_exact_snapshot(
            namespace,
            identity,
            refresh=False,
            pending_payload=pending,
        )
        token = enqueue.call_args.kwargs["kwargs"]["refresh_token"]

        def promote_then_report_terminal(*_args, **_kwargs):
            assert cache_module.activate_exact_refresh(namespace, identity, token)
            return {"status": "2", "status_name": "COMPLETED"}

        with patch(
            "tfc.temporal.common.client.get_workflow_status_sync",
            side_effect=promote_then_report_terminal,
        ):
            polled = read_or_schedule_exact_snapshot(
                namespace,
                identity,
                refresh=False,
                pending_payload=pending,
            )

    assert enqueue.call_count == 1
    assert polled["query_refreshing"] is True
    assert refresh_claim_is_current(namespace, identity, token) is True


def _refuse_exact_refresh_admission(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    def refuse(*_args, **_kwargs):
        return False

    monkeypatch.setattr(cache_module, "_renew_exact_refresh_admission", refuse)
    monkeypatch.setattr(cache_module, "_claim_exact_refresh_admission", refuse)


@pytest.mark.unit
@pytest.mark.django_db
def test_refused_activation_releases_claim_for_the_next_poll(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    namespace = "test-deferred-start"
    identity = {"organization_id": "org", "metric": "traffic"}
    token = begin_exact_refresh(namespace, identity)
    assert token

    activity = task_module.refresh_exact_aggregation_snapshot
    with (
        patch.object(activity, "apply_async") as enqueue,
        patch.object(cache_module, "logger") as log,
    ):
        with monkeypatch.context() as full_scope:
            _refuse_exact_refresh_admission(full_scope)
            activity.run_sync(
                namespace=namespace, identity=identity, refresh_token=token
            )
        log.info.assert_called_once_with(
            "exact_aggregation_refresh_activation_deferred", namespace=namespace
        )
        assert exact_refresh_state(namespace, identity) is None
        assert not refresh_claim_is_current(namespace, identity, token)
        enqueue.assert_not_called()

        polled = read_or_schedule_exact_snapshot(
            namespace, identity, refresh=False, pending_payload={}
        )

    enqueue.assert_called_once()
    new_token = enqueue.call_args.kwargs["kwargs"]["refresh_token"]
    assert new_token != token
    assert refresh_claim_is_current(namespace, identity, new_token)
    assert polled["query_refreshing"] is True


@pytest.mark.unit
@pytest.mark.django_db
def test_activation_error_still_records_a_failed_refresh(monkeypatch):
    """Only a refused admission is a deferral; a promotion error still fails."""

    from tracer.services import exact_aggregation_cache as cache_module
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    namespace = "test-activation-error"
    identity = {"organization_id": "org", "metric": "traffic"}
    token = begin_exact_refresh(namespace, identity)
    assert token

    def promotion_unavailable():
        raise RuntimeError("cache unavailable")

    monkeypatch.setattr(cache_module, "_refresh_lock_seconds", promotion_unavailable)
    monkeypatch.setattr(
        task_module,
        "_load_exact_payload",
        lambda *_args: pytest.fail("an unpromoted claim must not query ClickHouse"),
    )

    task_module.refresh_exact_aggregation_snapshot.run_sync(
        namespace=namespace,
        identity=identity,
        refresh_token=token,
    )

    assert exact_refresh_state(namespace, identity) == "failed"
    assert refresh_claim_is_current(namespace, identity, token) is False


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("failed_read", [1, 2], ids=["renew", "claim"])
def test_activation_admission_store_error_records_a_failed_refresh(
    monkeypatch, failed_read
):
    from tracer.services import exact_aggregation_cache as cache_module
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    namespace = "test-admission-error"
    identity = {"organization_id": "org", "metric": "traffic"}
    token = begin_exact_refresh(namespace, identity)
    assert token

    # With no admission member, renewal reads the scope first, then claim does.
    admission_key = cache_module._scope_admission_key(identity)
    real_get = cache.get
    admission_reads = 0

    def get_with_one_error(key, *args, **kwargs):
        nonlocal admission_reads
        if key == admission_key:
            admission_reads += 1
            if admission_reads == failed_read:
                raise RuntimeError("admission store unavailable")
        return real_get(key, *args, **kwargs)

    monkeypatch.setattr(cache, "get", get_with_one_error)
    monkeypatch.setattr(
        task_module,
        "_load_exact_payload",
        lambda *_args: pytest.fail("an admission error must not start a query"),
    )
    with patch.object(cache_module, "logger") as log:
        task_module.refresh_exact_aggregation_snapshot.run_sync(
            namespace=namespace, identity=identity, refresh_token=token
        )
        log.info.assert_not_called()
        log.warning.assert_called_once_with(
            "exact_aggregation_refresh_activation_failed",
            namespace=namespace,
            exc_info=True,
        )

    assert exact_refresh_state(namespace, identity) == "failed"
    assert not refresh_claim_is_current(namespace, identity, token)


@pytest.mark.unit
@pytest.mark.django_db
def test_start_with_a_replaced_token_is_not_current_and_leaves_the_new_claim():
    from tracer.services import exact_aggregation_cache as cache_module

    cache.clear()
    namespace = "test-start-not-current"
    identity = {"organization_id": "org", "metric": "traffic"}
    token = begin_exact_refresh(namespace, identity)
    assert token
    state_key = cache_module._refresh_state_key(namespace, identity)
    state_before = cache.get(state_key)

    assert (
        cache_module.start_exact_refresh(namespace, identity, "replaced-token")
        == "not_current"
    )
    assert refresh_claim_is_current(namespace, identity, token)
    assert cache.get(state_key) == state_before


@pytest.mark.unit
@pytest.mark.django_db
def test_refused_keepalive_renewal_preserves_the_running_claim(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    namespace = "test-refused-renewal"
    identity = {"organization_id": "org", "metric": "traffic"}
    token = begin_exact_refresh(namespace, identity)
    assert token
    assert cache_module.activate_exact_refresh(namespace, identity, token)

    with monkeypatch.context() as full_scope:
        _refuse_exact_refresh_admission(full_scope)
        assert not cache_module.activate_exact_refresh(namespace, identity, token)
    assert refresh_claim_is_current(namespace, identity, token)
    assert exact_refresh_state(namespace, identity) == "running"
    activity = task_module.refresh_exact_aggregation_snapshot
    with patch.object(activity, "apply_async") as enqueue:
        polled = read_or_schedule_exact_snapshot(
            namespace, identity, refresh=False, pending_payload={}
        )
    enqueue.assert_not_called()
    assert polled["query_refreshing"] is True


@pytest.mark.unit
@pytest.mark.django_db
def test_deferral_cleanup_error_keeps_the_nonfailure_disposition(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    namespace = "test-deferred-cleanup"
    identity = {"organization_id": "org", "metric": "traffic"}
    token = begin_exact_refresh(namespace, identity)
    assert token
    _refuse_exact_refresh_admission(monkeypatch)
    dispositions = []

    def finish_with_one_error(namespace, identity, token, *, succeeded):
        dispositions.append(succeeded)
        if len(dispositions) == 1:
            raise RuntimeError("cleanup unavailable")
        finish_exact_refresh(namespace, identity, token, succeeded=succeeded)

    monkeypatch.setattr(cache_module, "finish_exact_refresh", finish_with_one_error)
    monkeypatch.setattr(task_module, "finish_exact_refresh", finish_with_one_error)
    task_module.refresh_exact_aggregation_snapshot.run_sync(
        namespace=namespace, identity=identity, refresh_token=token
    )

    assert dispositions == [True, True]
    assert exact_refresh_state(namespace, identity) is None
    assert not refresh_claim_is_current(namespace, identity, token)


@pytest.mark.unit
@pytest.mark.django_db
def test_deferred_start_writes_the_queued_marker_and_no_busy_backoff(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    cache.clear()
    namespace = "test-deferred-queued"
    identity = {"organization_id": "org", "metric": "traffic"}
    token = begin_exact_refresh(namespace, identity)
    assert token
    assert cache_module._exact_refresh_queued(namespace, identity) is False
    _refuse_exact_refresh_admission(monkeypatch)

    assert cache_module.start_exact_refresh(namespace, identity, token) == "deferred"

    assert cache_module._exact_refresh_queued(namespace, identity) is True
    assert cache.get(cache_module._busy_backoff_key(namespace, identity)) is None
    assert exact_refresh_state(namespace, identity) is None
    assert not refresh_claim_is_current(namespace, identity, token)


@pytest.mark.unit
@pytest.mark.django_db
def test_expired_unstarted_dispatch_is_reclaimed_by_an_ordinary_poll(monkeypatch):
    """A terminal Temporal pre-activity failure is reclaimed without TTL wait."""

    from tracer.services import exact_aggregation_cache as cache_module
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    namespace = "observe-unstarted-reclaim"
    identity = {"project": "p", "metric": "traffic"}
    pending = {
        "metric_name": "traffic",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }
    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        first = read_or_schedule_exact_snapshot(
            namespace,
            identity,
            refresh=False,
            pending_payload=pending,
        )
        first_task = enqueue.call_args

        # Model the dispatch lease expiring because a mixed-version
        # worker rejected the unknown activity before this function ran.
        cache.delete(cache_module._refresh_lock_key(namespace, identity))
        cache.delete(cache_module._refresh_state_key(namespace, identity))

        second = read_or_schedule_exact_snapshot(
            namespace,
            identity,
            refresh=False,
            pending_payload=pending,
        )
        second_task = enqueue.call_args

    first_token = first_task.kwargs["kwargs"]["refresh_token"]
    second_token = second_task.kwargs["kwargs"]["refresh_token"]
    assert enqueue.call_count == 2
    assert first_token != second_token
    assert first_task.kwargs["task_id"] != second_task.kwargs["task_id"]
    assert first["query_refreshing"] is True
    assert second["query_refreshing"] is True

    monkeypatch.setattr(
        task_module,
        "_load_exact_payload",
        lambda *_args: pytest.fail("expired activity must not query ClickHouse"),
    )
    state_key = cache_module._refresh_state_key(namespace, identity)
    replacement_state = cache.get(state_key)
    assert replacement_state["token"] == second_token
    task_module.refresh_exact_aggregation_snapshot.run_sync(
        namespace=namespace,
        identity=identity,
        refresh_token=first_token,
    )
    assert refresh_claim_is_current(namespace, identity, second_token) is True
    assert cache.get(state_key) == replacement_state


@pytest.mark.unit
def test_cold_miss_without_a_persisted_claim_fails_closed_instead_of_spinning(
    monkeypatch,
):
    cache.clear()
    pending = {
        "metric_name": "cost",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }
    monkeypatch.setattr(
        "tracer.services.exact_aggregation_cache.begin_exact_refresh",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "tracer.services.exact_aggregation_cache.exact_refresh_state",
        lambda *_args: None,
    )

    result = read_or_schedule_exact_snapshot(
        "test-unavailable-cache",
        {"project": "p", "metric": "cost"},
        refresh=False,
        pending_payload=pending,
    )

    assert result["query_refresh_failed"] is True
    assert result["query_refreshing"] is False


@pytest.mark.unit
def test_cold_miss_enqueue_failure_releases_claim_and_fails_closed():
    cache.clear()
    identity = {"project": "p", "metric": "cost"}
    pending = {
        "metric_name": "cost",
        "data": [],
        "query_complete": False,
        "query_status": "pending",
        "query_sampled": False,
    }

    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async",
        side_effect=TimeoutError("Temporal unavailable"),
    ):
        result = read_or_schedule_exact_snapshot(
            "test-enqueue-failure",
            identity,
            refresh=False,
            pending_payload=pending,
        )

    assert result["query_refresh_failed"] is True
    assert result["query_refreshing"] is False
    assert exact_refresh_state("test-enqueue-failure", identity) == "failed"


@pytest.mark.unit
@pytest.mark.django_db
def test_background_worker_publishes_only_after_complete_loader(monkeypatch):
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    identity = {"project": "p", "metric": "tokens"}
    token = begin_exact_refresh("observe-test-worker", identity)
    assert token
    monkeypatch.setattr(
        task_module,
        "_load_exact_payload",
        lambda *_args: {
            "metric_name": "tokens",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        },
    )

    task_module.refresh_exact_aggregation_snapshot.run_sync(
        namespace="observe-test-worker",
        identity=identity,
        refresh_token=token,
    )

    polled = read_or_schedule_exact_snapshot(
        "observe-test-worker",
        identity,
        refresh=False,
        pending_payload={},
    )
    assert polled["query_status"] == "complete"
    assert exact_refresh_state("observe-test-worker", identity) is None


@pytest.mark.unit
@pytest.mark.django_db
def test_background_worker_failure_leaves_cache_unpublished_and_retryable(monkeypatch):
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    identity = {"project": "p", "metric": "errors"}
    token = begin_exact_refresh("observe-test-worker-failure", identity)
    assert token

    def fail(*_args):
        raise RuntimeError("private query detail")

    monkeypatch.setattr(task_module, "_load_exact_payload", fail)
    with pytest.raises(RuntimeError, match="exact aggregation refresh failed"):
        task_module.refresh_exact_aggregation_snapshot.run_sync(
            namespace="observe-test-worker-failure",
            identity=identity,
            refresh_token=token,
        )

    assert exact_refresh_state("observe-test-worker-failure", identity) == "failed"
    failed = read_or_schedule_exact_snapshot(
        "observe-test-worker-failure",
        identity,
        refresh=False,
        pending_payload={
            "metric_name": "errors",
            "data": [],
            "query_complete": False,
            "query_status": "pending",
            "query_sampled": False,
        },
    )
    assert failed["query_refresh_failed"] is True
    assert failed["query_refreshing"] is False


@pytest.mark.unit
def test_exact_refresh_has_a_dedicated_minimal_temporal_queue():
    from tfc.temporal.common.registry import (
        TEMPORAL_ACTIVITY_MODULES,
        get_activities_for_queue,
        get_workflows_for_queue,
    )
    from tfc.temporal.drop_in.decorator import (
        _ACTIVITY_REGISTRY,
        _ACTIVITY_WRAPPERS,
    )
    from tfc.temporal.drop_in.workflow import TaskRunnerWorkflow
    from tfc.temporal.sql_workbench import SQLExecutionWorkflow, SQLRetentionWorkflow
    from tracer.services import exact_aggregation_cache as cache_module
    from tracer.sql_workbench.tasks import execute_sql, purge_expired_sql_results
    from tracer.tasks.derived_metric import (
        capture_derived_metric_snapshot,
        compute_derived_metric,
    )
    from tracer.tasks.exact_aggregation import (
        EXACT_AGGREGATION_TASK_QUEUE,
        refresh_exact_aggregation_snapshot,
    )

    metadata = _ACTIVITY_REGISTRY[refresh_exact_aggregation_snapshot.name]
    assert metadata["queue"] == EXACT_AGGREGATION_TASK_QUEUE
    assert metadata["time_limit"] == EXACT_AGGREGATION_ACTIVITY_TIMEOUT_SECONDS
    assert metadata["max_retries"] == 0
    assert (
        metadata["schedule_to_start_timeout"]
        == EXACT_AGGREGATION_SCHEDULE_TO_START_TIMEOUT_SECONDS
    )
    assert (
        metadata["workflow_run_timeout"]
        == EXACT_AGGREGATION_WORKFLOW_RUN_TIMEOUT_SECONDS
    )
    assert (
        metadata["workflow_execution_timeout"]
        == EXACT_AGGREGATION_WORKFLOW_EXECUTION_TIMEOUT_SECONDS
    )
    assert metadata["workflow_run_timeout"] > (
        metadata["schedule_to_start_timeout"] + metadata["time_limit"]
    )
    assert "tracer.tasks" in TEMPORAL_ACTIVITY_MODULES
    assert set(get_workflows_for_queue(EXACT_AGGREGATION_TASK_QUEUE)) == {
        TaskRunnerWorkflow,
        SQLExecutionWorkflow,
        SQLRetentionWorkflow,
    }
    # SQL workflows use this control queue but never its single scan slot.
    # Derived metrics and saved-snapshot capture are native ClickHouse scans,
    # so they run on the admitted exact-aggregation worker behind that slot.
    admitted_tasks = (
        refresh_exact_aggregation_snapshot,
        compute_derived_metric,
        capture_derived_metric_snapshot,
    )
    registered_activities = get_activities_for_queue(EXACT_AGGREGATION_TASK_QUEUE)
    admitted_activities = {_ACTIVITY_WRAPPERS[task.name] for task in admitted_tasks}
    assert {_ACTIVITY_REGISTRY[task.name]["queue"] for task in admitted_tasks} == {
        EXACT_AGGREGATION_TASK_QUEUE
    }
    assert set(registered_activities) == admitted_activities
    assert _ACTIVITY_WRAPPERS[execute_sql.name] in get_activities_for_queue(
        "sql_workbench"
    )
    assert _ACTIVITY_WRAPPERS[
        purge_expired_sql_results.name
    ] in get_activities_for_queue("tasks_s")
    # Keep the activity registered on the former generic queue during rollout
    # so already-scheduled workflows can finish on an old queue worker. New
    # dispatches are asserted above to target only the admitted queue.
    assert _ACTIVITY_WRAPPERS[
        refresh_exact_aggregation_snapshot.name
    ] in get_activities_for_queue("tasks_xl")
    for generic_queue in (
        "default",
        "tasks_s",
        "tasks_l",
        "agent_compass",
        "trace_ingestion",
    ):
        assert admitted_activities.isdisjoint(get_activities_for_queue(generic_queue))
    assert (
        cache_module._refresh_dispatch_seconds()
        > EXACT_AGGREGATION_SCHEDULE_TO_START_TIMEOUT_SECONDS
    )
    assert cache_module._refresh_lock_seconds() > metadata["time_limit"]


@pytest.mark.unit
def test_exact_refresh_workflow_id_is_deterministic_and_opaque_per_claim():
    token = "do-not-expose-this-refresh-token"

    first = _exact_refresh_workflow_task_id(token)
    second = _exact_refresh_workflow_task_id(token)

    assert first == second
    assert first.startswith("exact-aggregation-")
    assert token not in first
    assert first != _exact_refresh_workflow_task_id(f"{token}-next")


@pytest.mark.unit
@pytest.mark.django_db
def test_redelivered_exact_refresh_cannot_publish_after_claim_finished(monkeypatch):
    from tracer.tasks import exact_aggregation as task_module

    cache.clear()
    identity = {"project": "p", "metric": "errors"}
    token = begin_exact_refresh("observe-test-redelivery", identity)
    assert token
    finish_exact_refresh(
        "observe-test-redelivery",
        identity,
        token,
        succeeded=True,
    )
    monkeypatch.setattr(
        task_module,
        "_load_exact_payload",
        lambda *_args: pytest.fail("a stale activity must not query ClickHouse"),
    )

    task_module.refresh_exact_aggregation_snapshot.run_sync(
        namespace="observe-test-redelivery",
        identity=identity,
        refresh_token=token,
    )


@pytest.mark.unit
def test_old_worker_cannot_publish_or_clear_a_newer_refresh_claim():
    cache.clear()
    namespace = "observe-test-token-fence"
    identity = {"project": "p", "metric": "latency"}
    old_token = begin_exact_refresh(namespace, identity)
    assert old_token
    finish_exact_refresh(namespace, identity, old_token, succeeded=False)
    new_token = begin_exact_refresh(namespace, identity)
    assert new_token and new_token != old_token
    payload = {
        "metric_name": "latency",
        "data": [{"timestamp": "2026-08-01T00:00:00", "value": 9}],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }

    assert (
        publish_exact_snapshot_for_refresh(
            namespace,
            identity,
            payload,
            old_token,
        )
        is None
    )
    finish_exact_refresh(namespace, identity, old_token, succeeded=True)

    assert refresh_claim_is_current(namespace, identity, new_token) is True
    assert read_exact_snapshot(namespace, identity) is None

    published = publish_exact_snapshot_for_refresh(
        namespace,
        identity,
        payload,
        new_token,
    )
    assert published is not None
    assert published["data"] == payload["data"]
    assert refresh_claim_is_current(namespace, identity, new_token) is False


@pytest.mark.unit
def test_redis_lua_fence_rejects_old_token_and_atomically_publishes_new(monkeypatch):
    import pickle

    from tracer.services import exact_aggregation_cache as cache_module

    class FakeRawRedis:
        def __init__(self):
            self.values = {}
            self.calls = []

        def eval(self, script, numkeys, *parts):
            keys = parts[:numkeys]
            args = parts[numkeys:]
            self.calls.append((script, keys, args))
            if script == cache_module._REDIS_FENCED_PUBLISH_SCRIPT:
                lock_key, snapshot_key, state_key = keys
                token, stored, _ttl_ms = args
                if self.values.get(lock_key) != token:
                    return 0
                self.values[snapshot_key] = stored
                self.values.pop(state_key, None)
                self.values.pop(lock_key, None)
                return 1
            if script == cache_module._REDIS_FENCED_FINISH_SCRIPT:
                lock_key, state_key = keys
                token, succeeded, failed_state, _ttl_ms = args
                if self.values.get(lock_key) != token:
                    return 0
                if str(succeeded) == "1":
                    self.values.pop(state_key, None)
                else:
                    self.values[state_key] = failed_state
                self.values.pop(lock_key, None)
                return 1
            if script == cache_module._REDIS_FENCED_ACTIVATE_SCRIPT:
                lock_key, state_key = keys
                token, _ttl_ms, running_state = args
                if self.values.get(lock_key) != token:
                    return 0
                self.values[lock_key] = token
                self.values[state_key] = running_state
                return 1
            raise AssertionError("unexpected Redis script")

    class FakeRedisAdapter:
        def __init__(self):
            self.raw = FakeRawRedis()

        def get_client(self, *, write):
            assert write is True
            return self.raw

        @staticmethod
        def make_key(key):
            return f"futureagi:1:{key}"

        @staticmethod
        def encode(value):
            return pickle.dumps(value)

    adapter = FakeRedisAdapter()
    monkeypatch.setattr(cache_module, "cache", SimpleNamespace(client=adapter))
    namespace = "observe-test-redis-token-fence"
    identity = {"project": "p", "metric": "traffic"}
    old_token = "old-token"
    new_token = "new-token"
    lock_key = adapter.make_key(cache_module._refresh_lock_key(namespace, identity))
    state_key = adapter.make_key(cache_module._refresh_state_key(namespace, identity))
    snapshot_key = adapter.make_key(
        cache_module.snapshot_cache_key(namespace, identity)
    )
    adapter.raw.values[lock_key] = adapter.encode(new_token)
    adapter.raw.values[state_key] = adapter.encode(
        {"status": "running", "token": new_token}
    )
    payload = {
        "metric_name": "traffic",
        "data": [],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }

    assert (
        cache_module.publish_exact_snapshot_for_refresh(
            namespace,
            identity,
            payload,
            old_token,
        )
        is None
    )
    cache_module.finish_exact_refresh(
        namespace,
        identity,
        old_token,
        succeeded=False,
    )
    assert adapter.raw.values[lock_key] == adapter.encode(new_token)
    assert snapshot_key not in adapter.raw.values

    assert cache_module.activate_exact_refresh(namespace, identity, old_token) is False
    assert cache_module.activate_exact_refresh(namespace, identity, new_token) is True

    published = cache_module.publish_exact_snapshot_for_refresh(
        namespace,
        identity,
        payload,
        new_token,
    )

    assert published is not None
    assert lock_key not in adapter.raw.values
    assert state_key not in adapter.raw.values
    assert pickle.loads(adapter.raw.values[snapshot_key])["payload"] == payload
    assert [call[0] for call in adapter.raw.calls] == [
        cache_module._REDIS_FENCED_PUBLISH_SCRIPT,
        cache_module._REDIS_FENCED_FINISH_SCRIPT,
        cache_module._REDIS_FENCED_ACTIVATE_SCRIPT,
        cache_module._REDIS_FENCED_ACTIVATE_SCRIPT,
        cache_module._REDIS_FENCED_PUBLISH_SCRIPT,
    ]


@pytest.mark.unit
def test_snapshot_key_changes_when_exact_query_contract_version_changes(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    identity = {"project": "p", "metric": "latency"}
    current_key = cache_module.snapshot_cache_key("observe-system-graph", identity)

    monkeypatch.setattr(cache_module, "_CACHE_VERSION", 1)
    legacy_key = cache_module.snapshot_cache_key("observe-system-graph", identity)

    assert current_key.startswith("exact-aggregation:v7:")
    assert legacy_key.startswith("exact-aggregation:v1:")
    assert current_key != legacy_key


@pytest.mark.unit
def test_snapshot_key_fails_closed_for_unknown_identity_types():
    with pytest.raises(TypeError, match="unsupported snapshot identity type"):
        snapshot_cache_key("test", {"bad": object()})


@pytest.mark.unit
def test_skill_snapshot_reads_as_miss_after_load_via_denylist_change(settings):
    import hashlib

    from tracer.services import exact_aggregation_cache as cache_module

    cache.clear()
    namespace = "dashboard-query"
    skill_filter = {
        "column_id": "skill.version_id",
        "filter_config": {
            "col_type": "SKILL",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "v",
        },
    }
    skill_identity = {
        "workspace_id": "w",
        "query_config": {"filters": [skill_filter]},
    }
    plain_identity = {"workspace_id": "w", "query_config": {"filters": []}}
    payload = {
        "metric_name": "traffic",
        "data": [{"timestamp": "2026-08-01T00:00:00", "value": 4}],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    pending = {
        **payload,
        "data": [],
        "query_complete": False,
        "query_status": "pending",
    }

    settings.SKILLS_LOAD_VIA_DENYLIST = {}
    keys = {}
    for name, identity in (("skill", skill_identity), ("plain", plain_identity)):
        # An empty denylist keeps the pre-B7 key byte for byte.
        keys[name] = snapshot_cache_key(namespace, identity)
        digest = hashlib.sha256(
            cache_module._canonical_json(identity).encode("utf-8")
        ).hexdigest()
        assert keys[name] == (
            f"exact-aggregation:v{cache_module._CACHE_VERSION}:{namespace}:{digest}"
        )
        publish_exact_snapshot(namespace, identity, payload)
    assert read_exact_snapshot(namespace, skill_identity)["data"] == payload["data"]

    # The denial only runs in SQL, on a miss: a SKILL snapshot computed under
    # the old list must not be served.
    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["host.claude-code"]}
    assert snapshot_cache_key(namespace, skill_identity) != keys["skill"]
    assert read_exact_snapshot(namespace, skill_identity) is None
    probe = read_or_schedule_exact_snapshot(
        namespace,
        skill_identity,
        refresh=False,
        pending_payload=pending,
        schedule_on_miss=False,
    )
    assert probe["query_status"] == "pending" and probe["data"] == []
    # Identities that cannot read skill loads keep their snapshots.
    assert snapshot_cache_key(namespace, plain_identity) == keys["plain"]
    assert read_exact_snapshot(namespace, plain_identity)["data"] == payload["data"]

    settings.SKILLS_LOAD_VIA_DENYLIST = {"*": ["host.codex"]}
    assert read_exact_snapshot(namespace, skill_identity) is None
    settings.SKILLS_LOAD_VIA_DENYLIST = {}
    assert snapshot_cache_key(namespace, skill_identity) == keys["skill"]


@pytest.mark.unit
def test_cache_outage_does_not_hide_a_fresh_exact_result(monkeypatch):
    from tracer.services import exact_aggregation_cache as cache_module

    class BrokenCache:
        def set(self, *_args, **_kwargs):
            raise ConnectionError("redis unavailable")

    monkeypatch.setattr(cache_module, "cache", BrokenCache())
    published = publish_exact_snapshot(
        "test-outage",
        {"project": "p"},
        {
            "metric_name": "traffic",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        },
    )

    assert published["query_complete"] is True
    assert published["query_cached"] is False
    assert published["query_completed_at"]


class _ConcurrentArrivalAnalytics:
    def __init__(self):
        self.partition_calls = []

    def execute(self, query, params, *, timeout_ms, settings):
        if "now64" in query:
            return SimpleNamespace(
                data=[{"version_ceiling": 900}],
                columns=["version_ceiling"],
            )
        self.partition_calls.append((query, dict(params), dict(settings)))
        # Pretend a newer physical version arrives after the first partition.
        # The service must keep using the original ceiling for every partition.
        return SimpleNamespace(data=[], columns=["time_bucket"])


class _BudgetSplittingAnalytics:
    def __init__(self, *, error_code: int = 159):
        self.error_code = error_code
        self.partition_calls = []


def _exact_multi_filters(start: datetime, end: datetime) -> list[dict]:
    return [
        _time_filter(start, end),
        {
            "column_id": "final_status",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["Rechazado"],
            },
        },
        {
            "column_id": "confidence",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "number",
                "filter_op": "greater_than_or_equal",
                "filter_value": 0.8,
            },
        },
    ]


def _exact_reported_sparse_filters(start: datetime, end: datetime) -> list[dict]:
    return [
        _time_filter(start, end),
        {
            "column_id": "annotator",
            "filter_config": {
                "filter_type": "annotator",
                "filter_op": "is_null",
                "filter_value": None,
            },
        },
        {
            "column_id": "total_tokens",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "number",
                "filter_op": "greater_than",
                "filter_value": 1,
            },
        },
        {
            "column_id": "ai_interruption_count",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "number",
                "filter_op": "greater_than",
                "filter_value": 3,
            },
        },
    ]


@pytest.mark.unit
def test_exact_span_partition_boundary_does_not_revive_a_winning_tombstone():
    start = datetime(2026, 8, 1)
    end = start + timedelta(minutes=12)
    physical_rows = [
        # ``start_time`` comes from the producer and the stateless collector can
        # receive a corrected value on a newer re-poll. These two rows share the
        # table's actual RMT identity because its time component is the hour.
        # A five-minute PREWHERE split would revive v1; an hour-aligned scan
        # resolves the tombstone before applying the requested output bounds.
        {
            "id": "moved-across-five-minute-cut",
            "trace_id": "trace-deleted",
            "start_time": start + timedelta(minutes=4, seconds=59),
            "version": 1,
            "is_deleted": 0,
            "final_status": "Rechazado",
        },
        {
            "id": "moved-across-five-minute-cut",
            "trace_id": "trace-deleted",
            "start_time": start + timedelta(minutes=5, seconds=1),
            "version": 2,
            "is_deleted": 1,
            "final_status": "Rechazado",
        },
        # A mutable predicate changes from non-match to match; only v2 counts.
        {
            "id": "latest-match",
            "trace_id": "trace-match",
            "start_time": start + timedelta(minutes=1),
            "version": 1,
            "is_deleted": 0,
            "final_status": "Pendiente",
        },
        {
            "id": "latest-match",
            "trace_id": "trace-match",
            "start_time": start + timedelta(minutes=1),
            "version": 2,
            "is_deleted": 0,
            "final_status": "Rechazado",
        },
        {
            "id": "tail-match",
            "trace_id": "trace-tail",
            "start_time": start + timedelta(minutes=11),
            "version": 1,
            "is_deleted": 0,
            "final_status": "Rechazado",
        },
        # The request end is exclusive.
        {
            "id": "outside-end",
            "trace_id": "trace-outside",
            "start_time": end,
            "version": 1,
            "is_deleted": 0,
            "final_status": "Rechazado",
        },
    ]
    columns = [
        "time_bucket",
        "latency_sum",
        "total_tokens",
        "cost_sum",
        "traffic_count",
        "prompt_tokens",
        "completion_tokens",
        "error_count",
    ]

    class Analytics:
        def __init__(self):
            self.physical_ids_by_partition = []

        def execute(self, query, params, **_kwargs):
            assert "argMax(" in query
            assert "tupleElement(graph_latest_row, 8) = 0" in query
            partition_rows = [
                row
                for row in physical_rows
                if params["graph_partition_start"]
                <= row["start_time"]
                < params["graph_partition_end"]
            ]
            self.physical_ids_by_partition.append([row["id"] for row in partition_rows])
            latest = {}
            for row in partition_rows:
                identity = (
                    row["trace_id"],
                    row["id"],
                    row["start_time"].replace(minute=0, second=0, microsecond=0),
                )
                if (
                    identity not in latest
                    or row["version"] > latest[identity]["version"]
                ):
                    latest[identity] = row
            matches = [
                row
                for row in latest.values()
                if not row["is_deleted"]
                and row["final_status"] == "Rechazado"
                and params["graph_contribution_start"]
                <= row["start_time"]
                < params["graph_contribution_end"]
            ]
            data = [
                {
                    "time_bucket": row["start_time"].replace(second=0, microsecond=0),
                    "latency_sum": 10,
                    "total_tokens": 1,
                    "cost_sum": Decimal("0.01"),
                    "traffic_count": 1,
                    "prompt_tokens": 1,
                    "completion_tokens": 0,
                    "error_count": 0,
                }
                for row in matches
            ]
            return SimpleNamespace(data=data, columns=columns)

    filters = [
        _time_filter(start, end),
        {
            "column_id": "final_status",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["Rechazado"],
            },
        },
    ]
    analytics = Analytics()
    result = read_exact_system_graph(
        analytics=analytics,
        project_id="11111111-1111-4111-8111-111111111111",
        filters=filters,
        interval="minute",
        metric_id="traffic",
        observe_type="span",
    )

    assert analytics.physical_ids_by_partition == [
        [
            "moved-across-five-minute-cut",
            "moved-across-five-minute-cut",
            "latest-match",
            "latest-match",
            "tail-match",
            "outside-end",
        ]
    ]
    assert sum(point["value"] for point in result["data"]) == 2
    assert result["query_count"] == 1
    assert result["query_sampled"] is False


def _exact_structured_filters(start: datetime, end: datetime) -> list[dict]:
    return [
        _time_filter(start, end),
        {
            "column_id": "final_status",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "Rechazado",
            },
        },
        {
            "column_id": "tags",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "array",
                "filter_op": "contains",
                "filter_value": ["vip", 7, True],
            },
        },
        {
            "column_id": "profile",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "map",
                "filter_op": "contains",
                "filter_value": {"tier": "gold", "enabled": True},
            },
        },
        {
            "column_id": "legacy_payload",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "json",
                "filter_op": "contains",
                "filter_value": {"kind": "customer"},
            },
        },
    ]


def _combined_relation_filters(start: datetime, end: datetime) -> list[dict]:
    return [
        _time_filter(start, end),
        {
            "column_id": "has_eval",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "boolean",
                "filter_op": "equals",
                "filter_value": True,
            },
        },
        {
            "column_id": "has_annotation",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "boolean",
                "filter_op": "equals",
                "filter_value": True,
            },
        },
        {
            "column_id": "user_id",
            "filter_config": {
                "col_type": "TRACE_END_USER",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "customer-42",
            },
        },
    ]


def _stub_annotation_label_ids(monkeypatch, exact_module) -> None:
    """Keep SQL-shape tests independent of the PostgreSQL label catalog."""

    monkeypatch.setattr(
        exact_module,
        "_annotation_label_ids_for_filters",
        lambda _project_id, _filters: ("55555555-5555-4555-8555-555555555555",),
    )


class _RelationSnapshotAnalytics:
    def __init__(self, *, fail_table: str | None = None):
        self.fail_table = fail_table
        self.capture_calls: list[str] = []
        self.main_calls = []

    def execute(self, query, params, *, timeout_ms, settings):
        if "toUnixTimestamp64Nano(now64" in query:
            self.capture_calls.append("spans")
            return SimpleNamespace(
                data=[{"version_ceiling": 900}],
                columns=["version_ceiling"],
            )
        if "max(_peerdb_version)" in query and "FROM tracer_eval_logger" in query:
            self.capture_calls.append("tracer_eval_logger")
            if self.fail_table == "tracer_eval_logger":
                raise RuntimeError("eval ceiling unavailable")
            return SimpleNamespace(
                data=[{"version_ceiling": 701}],
                columns=["version_ceiling"],
            )
        if "max(_peerdb_version)" in query and "FROM model_hub_score" in query:
            self.capture_calls.append("model_hub_score")
            if self.fail_table == "model_hub_score":
                raise RuntimeError("score ceiling unavailable")
            return SimpleNamespace(
                data=[{"version_ceiling": 801}],
                columns=["version_ceiling"],
            )
        if "max(toUnixTimestamp64Micro(version))" in query:
            table = next(
                (
                    name
                    for name in (
                        "end_user_id_remap",
                        "trace_session_id_remap",
                        "end_users",
                    )
                    if f"FROM {name}" in query
                ),
                "unknown_datetime_relation",
            )
            self.capture_calls.append(table)
            if self.fail_table == table:
                raise RuntimeError(f"{table} ceiling unavailable")
            return SimpleNamespace(
                data=[{"version_ceiling": 901}],
                columns=["version_ceiling"],
            )
        self.main_calls.append((query, dict(params), dict(settings)))
        if params.get("candidate_trace_ids"):
            return SimpleNamespace(
                data=[
                    {"trace_id": trace_id} for trace_id in params["candidate_trace_ids"]
                ],
                columns=["trace_id"],
            )
        if params.get("candidate_span_ids"):
            return SimpleNamespace(
                data=[
                    {"id": span_id, "identity_count": 1, "matched": 1}
                    for span_id in params["candidate_span_ids"]
                ],
                columns=["id", "identity_count", "matched"],
            )
        return SimpleNamespace(data=[], columns=["time_bucket"])


@pytest.mark.unit
def test_user_id_relation_filter_uses_one_statement_and_curated_remap():
    analytics = _RelationSnapshotAnalytics()
    start = datetime(2026, 1, 1)
    end = start + timedelta(minutes=5)
    user_filter = _combined_relation_filters(start, end)[-1]

    result = read_exact_system_graph(
        analytics=analytics,
        project_id="11111111-1111-4111-8111-111111111111",
        filters=[_time_filter(start, end), user_filter],
        interval="day",
        metric_id="traffic",
        observe_type="span",
    )

    assert analytics.capture_calls == []
    assert len(analytics.main_calls) == 1
    query, _params, _settings = analytics.main_calls[0]
    assert query.count("FROM spans") == 2
    assert "AND (project_id, trace_id) IN (" in query
    assert "SELECT project_id, trace_id" in query
    assert "AS graph_monetary_spans" in query
    assert "FROM spans FINAL" not in query
    assert "argMax(" in query
    assert query.count("FROM end_users AS eu FINAL") == 1
    assert query.count("FROM end_user_id_remap FINAL") == 1
    assert "graph_relation_end_user_id" in query
    assert result["query_complete"] is True


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["span"])
def test_exact_system_graph_combines_scalar_array_map_and_legacy_json(observe_type):
    analytics = _ConcurrentArrivalAnalytics()
    start = datetime(2026, 8, 1)
    end = start + timedelta(minutes=12)

    result = read_exact_system_graph(
        analytics=analytics,
        project_id="11111111-1111-4111-8111-111111111111",
        filters=_exact_structured_filters(start, end),
        interval="day",
        metric_id="traffic",
        observe_type=observe_type,
    )

    assert len(analytics.partition_calls) == 1
    query, params, settings = analytics.partition_calls[0]
    assert "attrs_string" in query
    assert "JSONExtractArrayRaw(attributes_extra" in query
    assert "JSONExtractRaw(attributes_extra" in query
    assert "toString(JSONType(attributes_extra" in query
    assert params["start_date"] == start
    assert params["end_date"] == end
    assert params["graph_partition_start"] == start
    assert params["graph_partition_end"] == start + timedelta(hours=1)
    assert params["graph_contribution_start"] == start
    assert params["graph_contribution_end"] == end
    assert params["graph_filter_2_latest_filter_key_2"] == "tags"
    assert params["graph_filter_3_latest_filter_key_3"] == "profile"
    assert params["graph_filter_4_latest_filter_key_4"] == "legacy_payload"
    assert "additional_table_filters" not in settings
    assert query.count("FROM spans") == 2
    assert "SELECT project_id, trace_id" in query
    assert (
        "GROUP BY project_id, observation_type, service_name, "
        "toStartOfHour(start_time), trace_id, id"
    ) in " ".join(query.split())
    assert query.count("PREWHERE project_id = %(project_id)s") == 2
    assert query.index("AS graph_monetary_spans") < query.rindex("WHERE ")
    assert "FROM spans FINAL" not in query
    assert "argMax(" in query
    assert "toUInt8(is_deleted)" in query
    assert "tupleElement(graph_latest_row, 8) = 0" in query
    assert "PREWHERE project_id = %(project_id)s" in query
    prewhere = query.split("PREWHERE", 1)[1].split("AND (project_id, trace_id)", 1)[0]
    assert "project_id" in prewhere
    assert "start_time" in prewhere
    assert "attrs_" not in prewhere
    assert "is_deleted" not in prewhere
    assert "snapshot_version_ceiling" not in params
    assert "AS latest_spans" not in query
    assert "SELECT DISTINCT trace_id" not in query
    assert "OVER (PARTITION BY trace_id) AS graph_match_" not in query
    assert "graph_bucket_match_" not in query
    assert "AS latency_sum" in query
    assert "AS cost_sum" in query
    assert "AS error_count" in query
    assert result["query_count"] == 1
    assert result["query_complete"] is True
    assert result["query_sampled"] is False


@pytest.mark.unit
def test_exact_span_graph_merges_additive_partitions_only_after_all_succeed():
    from tracer.services.trajectdb import exact_graph_reads as exact_module

    start = datetime(2026, 8, 1)
    end = start + timedelta(minutes=12)
    bucket = start
    columns = [
        "time_bucket",
        "latency_sum",
        "total_tokens",
        "cost_sum",
        "traffic_count",
        "prompt_tokens",
        "completion_tokens",
        "error_count",
    ]

    class Analytics:
        def __init__(self):
            self.calls = []

        def execute(self, query, params, *, timeout_ms, settings):
            self.calls.append((query, dict(params), timeout_ms, dict(settings)))
            return SimpleNamespace(
                data=[
                    {
                        "time_bucket": bucket,
                        "latency_sum": 30,
                        "total_tokens": 9,
                        "cost_sum": Decimal("0.30"),
                        "traffic_count": 2,
                        "prompt_tokens": 5,
                        "completion_tokens": 4,
                        "error_count": 1,
                    }
                ],
                columns=columns,
            )

    analytics = Analytics()
    result = read_exact_system_graph(
        analytics=analytics,
        project_id="11111111-1111-4111-8111-111111111111",
        filters=_exact_structured_filters(start, end),
        interval="minute",
        metric_id="latency",
        observe_type="span",
    )

    assert len(analytics.calls) == 1
    assert [
        (
            call[1]["graph_partition_start"],
            call[1]["graph_partition_end"],
        )
        for call in analytics.calls
    ] == [
        (start, start + timedelta(hours=1)),
    ]
    assert all(
        0 < call[2] <= exact_module.EXACT_GRAPH_SPAN_PARTITION_QUERY_TIMEOUT_MS
        for call in analytics.calls
    )
    assert all(call[3]["max_threads"] == 1 for call in analytics.calls)
    assert all("max_rows_to_read" not in call[3] for call in analytics.calls)
    assert all(
        call[3]["max_bytes_to_read"] == exact_module.EXACT_GRAPH_MAX_BYTES_TO_READ
        for call in analytics.calls
    )
    nonzero = [point for point in result["data"] if point["value"]]
    assert nonzero == [
        {
            "timestamp": "2026-08-01T00:00:00+00:00",
            "value": 15.0,
            "primary_traffic": 2,
        }
    ]
    assert result["query_count"] == 1
    assert result["query_complete"] is True
    assert result["query_sampled"] is False


@pytest.mark.unit
def test_exact_all_system_metrics_uses_one_readonly_statement():
    analytics = _ConcurrentArrivalAnalytics()
    start = datetime(2026, 8, 1)
    end = datetime(2026, 8, 5)

    result = read_exact_all_system_metrics(
        analytics=analytics,
        project_id="11111111-1111-4111-8111-111111111111",
        filters=_exact_multi_filters(start, end),
        interval="day",
    )

    query, params, settings = analytics.partition_calls[0]
    assert query.count("FROM spans") == 1
    assert "FROM spans FINAL" not in query
    assert "argMax(" in query
    assert "AS latest_spans" not in query
    assert "OVER (PARTITION BY trace_id)" not in query
    assert "attrs_string" in query and "attrs_number" in query
    assert "snapshot_version_ceiling" not in params
    assert "additional_table_filters" not in settings
    assert len(analytics.partition_calls) == 1
    assert result["query_count"] == 1
    assert "query_snapshot_version_ceiling" not in result
    assert result["query_complete"] is True
    assert result["query_sampled"] is False


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_exact_system_graph_empty_datetime_domain_issues_no_clickhouse_query(
    observe_type,
):
    analytics = _ConcurrentArrivalAnalytics()

    result = read_exact_system_graph(
        analytics=analytics,
        project_id="11111111-1111-4111-8111-111111111111",
        filters=[
            {
                "column_id": "start_time",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "is_null",
                    "filter_value": None,
                },
            }
        ],
        interval="day",
        metric_id="traffic",
        observe_type=observe_type,
    )

    assert analytics.partition_calls == []
    assert result["query_count"] == 0
    assert result["query_complete"] is True
    assert result["query_sampled"] is False


class _ExactEntityAnalytics:
    def __init__(self):
        self.main_calls = []

    def execute(self, query, params, *, timeout_ms, settings):
        if "toUnixTimestamp64Nano(now64" in query:
            return SimpleNamespace(
                data=[{"version_ceiling": 900}],
                columns=["version_ceiling"],
            )
        if "max(toUnixTimestamp64Micro(version))" in query:
            return SimpleNamespace(
                data=[{"version_ceiling": 901}],
                columns=["version_ceiling"],
            )
        self.main_calls.append((query, dict(params), dict(settings)))
        return SimpleNamespace(
            data=[],
            columns=["time_bucket", "value", "primary_traffic"],
        )


class _EntityBudgetSplittingAnalytics:
    def __init__(self, *, always_fail=False):
        self.always_fail = always_fail
        self.main_calls = []


def _assert_entity_output_partitions(calls, start, end):
    """Assert one current-state statement covers the complete entity window."""

    assert len(calls) == 1
    _query, params, settings = calls[0]
    assert params["start_date"] == start
    assert params["end_date"] == end
    assert params["snapshot_start_date"] == start
    assert params["snapshot_end_date"] == end
    assert "additional_table_filters" not in settings


@pytest.mark.unit
def test_direct_exact_graph_readers_share_deadline_and_fence_final_publication(
    monkeypatch,
):
    import inspect

    from tracer.services.trajectdb import exact_graph_reads as exact_module

    direct_readers = (
        exact_module.read_exact_system_graph,
        exact_module.read_exact_agent_graph,
        exact_module.read_exact_all_system_metrics,
        exact_module.read_exact_eval_graph,
        exact_module.read_exact_annotation_graph,
        exact_module.read_exact_user_system_graph,
        exact_module.read_exact_session_system_graph,
    )
    for reader in direct_readers:
        assert "_finalize_exact_graph_payload" in inspect.getsource(reader)

    clock = {"value": 0.0}
    observed_timeouts: list[int] = []

    class SlowPoints:
        def __iter__(self):
            clock["value"] = exact_module.EXACT_GRAPH_QUERY_TIMEOUT_MS / 1000 + 0.001
            return iter(())

    class Builder:
        def __init__(self, **_kwargs):
            pass

        @staticmethod
        def build():
            clock["value"] = 5.0
            return "SELECT 1", {}

        @staticmethod
        def format_result(_rows, _columns):
            return {"latency": SlowPoints(), "traffic": []}

    class Analytics:
        @staticmethod
        def execute(_query, _params, *, timeout_ms, settings):
            del settings
            observed_timeouts.append(timeout_ms)
            return SimpleNamespace(data=[], columns=[])

    start = datetime(2026, 1, 1)
    end = datetime(2026, 1, 2)
    monkeypatch.setattr(exact_module, "TimeSeriesQueryBuilder", Builder)
    monkeypatch.setattr(exact_module, "monotonic", lambda: clock["value"])

    with pytest.raises(ExactGraphReadError, match="deadline exceeded"):
        read_exact_system_graph(
            analytics=Analytics(),
            project_id="22222222-2222-4222-8222-222222222222",
            filters=[_time_filter(start, end)],
            interval="day",
            metric_id="latency",
            observe_type="span",
        )

    assert observed_timeouts == [exact_module.EXACT_GRAPH_WALL_DEADLINE_MS - 5_000]


@pytest.mark.unit
def test_exact_session_graph_combines_native_session_and_aggregate_filters():
    analytics = _ExactEntityAnalytics()
    start = datetime(2026, 1, 1)
    end = datetime(2026, 3, 15)
    session_id = "11111111-1111-4111-8111-111111111111"
    filters = [
        _time_filter(start, end),
        {
            "column_id": "status",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "ERROR",
            },
        },
        {
            "column_id": "session_id",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": [session_id],
            },
        },
        {
            "column_id": "duration",
            "filter_config": {
                "filter_type": "number",
                "filter_op": "greater_than_or_equal",
                "filter_value": 5,
            },
        },
        {
            "column_id": "total_cost",
            "filter_config": {
                "filter_type": "number",
                "filter_op": "less_than",
                "filter_value": 10,
            },
        },
        {
            "column_id": "first_message",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "contains",
                "filter_value": "hello",
            },
        },
        {
            "column_id": "last_message",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "is_not_null",
                "filter_value": None,
            },
        },
    ]

    result = read_exact_session_system_graph(
        analytics=analytics,
        project_id="22222222-2222-4222-8222-222222222222",
        filters=filters,
        interval="day",
        metric_id="session_count",
    )

    # The full exact range is evaluated by one current-state statement.
    _assert_entity_output_partitions(analytics.main_calls, start, end)
    query, params, _settings = analytics.main_calls[0]
    assert params["start_date"] == start
    assert params["end_date"] == end
    assert params["exact_session_id_1"] == (session_id,)
    assert params["session_having_1"] == 5
    assert params["session_having_2"] == 10
    assert params["session_having_3"] == "hello"
    assert "session_duration >= %(session_having_1)s" in query
    assert "session_start >= fromUnixTimestamp64Micro(%(start_date_us)s)" in query
    assert "candidate_physical_session_ids AS" in query
    assert "candidate_session_remap_target_new_ids AS" in query
    assert "candidate_sessions AS" in query
    assert "OVER (PARTITION BY new_id)" not in query
    assert "session_total_cost < %(session_having_2)s" in query
    assert "argMin(rs.input, rs.start_time) AS first_message" in query
    assert "argMax(rs.input, rs.start_time) AS last_message" in query
    assert (
        "positionUTF8(lowerUTF8(toString(first_message)), "
        "lowerUTF8(toString(%(session_having_3)s))) > 0" in query
    )
    assert "(last_message IS NOT NULL AND last_message != '')" in query
    assert "span_attr_str['first_message']" not in query
    assert "span_attr_str['last_message']" not in query
    assert "rs.trace_session_id, ts_remap.survivor_id) IN" in query
    assert result["query_complete"] is True
    assert result["query_sampled"] is False


@pytest.mark.unit
def test_exact_session_scalar_filters_intersect_after_session_membership():
    analytics = _ExactEntityAnalytics()
    start = datetime(2026, 1, 1, 0, 2)
    end = datetime(2026, 3, 15, 3, 4)
    filters = [
        _time_filter(start, end),
        {
            "column_id": "status",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "ERROR",
            },
        },
        {
            "column_id": "customer_tier",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "gold",
            },
        },
        {
            "column_id": "region",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "west",
            },
        },
    ]

    read_exact_session_system_graph(
        analytics=analytics,
        project_id="22222222-2222-4222-8222-222222222222",
        filters=filters,
        interval="day",
        metric_id="total_tokens",
    )

    query, params, _settings = analytics.main_calls[0]
    candidate_sql = query.split("candidate_sessions AS (", 1)[1].split(
        "),\n    latest_session_filter_spans AS (", 1
    )[0]
    matching_sql = query.split("latest_session_filter_spans AS (", 1)[1].split(
        "),\n    selected_sessions AS (", 1
    )[0]
    hydration_sql = query.split("selected_sessions AS (", 1)[1].split(
        "\n    SELECT\n", 1
    )[1]
    hydration_sql = hydration_sql.split(") AS exact_sessions", 1)[0]

    # Candidate discovery is entity-safe but filter-free. Each leaf is tested
    # independently over all traces in the candidate session, so three
    # different sibling traces can establish the three-way intersection.
    assert "session_scalar_" not in candidate_sql
    assert matching_sql.count("countIf(") == 3
    assert "GROUP BY session_id" in matching_sql
    assert "HAVING countIf(" in matching_sql
    assert "SELECT session_id FROM selected_sessions" in hydration_sql

    # Hydration is deliberately free of the selection predicates: the metric
    # sums every live root in the selected session, including non-matching
    # sibling traces. Per-leaf namespacing also prevents equal compiler-local
    # parameter names from overwriting each other.
    assert "session_scalar_" not in hydration_sql
    assert params["session_scalar_latest_filter_param_0"] == "error"
    assert params["session_scalar_latest_filter_param_1"] == "gold"
    assert params["session_scalar_latest_filter_param_2"] == "west"
    assert params["snapshot_scan_start_date"] == datetime(2026, 1, 1)
    assert params["snapshot_scan_end_date"] == datetime(2026, 3, 15, 4)
    assert "start_time >= %(snapshot_scan_start_date)s" in matching_sql
    assert "start_time < %(snapshot_scan_end_date)s" in matching_sql
    assert (
        "latest_start_time >= fromUnixTimestamp64Micro(%(snapshot_start_date_us)s)"
        in matching_sql
    )
    assert (
        "latest_start_time < fromUnixTimestamp64Micro(%(snapshot_end_date_us)s)"
        in matching_sql
    )
    assert "%(start_date)s" not in matching_sql
    assert "%(end_date)s" not in matching_sql


@pytest.mark.unit
def test_exact_session_system_graph_supports_array_map_and_legacy_json_filters():
    analytics = _ExactEntityAnalytics()
    start = datetime(2026, 1, 1)
    end = datetime(2026, 3, 15)

    result = read_exact_session_system_graph(
        analytics=analytics,
        project_id="22222222-2222-4222-8222-222222222222",
        filters=_exact_structured_filters(start, end),
        interval="day",
        metric_id="session_count",
    )

    _assert_entity_output_partitions(analytics.main_calls, start, end)
    query, params, settings = analytics.main_calls[0]
    assert "latest_session_filter_spans AS" in query
    assert query.count("countIf(") >= 4
    assert "argMax(start_time, _version) AS latest_start_time" in query
    assert "argMax(is_deleted, _version) AS latest_is_deleted" in query
    assert "WHERE latest_is_deleted = 0" in query
    assert (
        "GROUP BY\n            project_id,\n            observation_type,\n"
        "            service_name,\n            toStartOfHour(start_time),\n"
        "            trace_id,\n            id" in query
    )
    assert "JSONExtractArrayRaw(attributes_extra" in query
    assert "JSONExtractRaw(attributes_extra" in query
    assert params["snapshot_start_date"] == start
    assert params["snapshot_end_date"] == end
    assert "additional_table_filters" not in settings
    assert result["query_complete"] is True
    assert result["query_sampled"] is False


@pytest.mark.unit
@pytest.mark.parametrize(
    ("column_id", "filter_op", "filter_value", "expected_sql", "expected_param"),
    [
        (
            "first_message",
            "equals",
            "hello",
            "first_message = %(session_having_1)s",
            "hello",
        ),
        (
            "first_message",
            "not_equals",
            "hello",
            "first_message != %(session_having_1)s",
            "hello",
        ),
        (
            "first_message",
            "contains",
            "hello",
            "positionUTF8(lowerUTF8(toString(first_message)), "
            "lowerUTF8(toString(%(session_having_1)s))) > 0",
            "hello",
        ),
        (
            "last_message",
            "not_contains",
            "bye",
            "positionUTF8(lowerUTF8(toString(last_message)), "
            "lowerUTF8(toString(%(session_having_1)s))) = 0",
            "bye",
        ),
        (
            "first_message",
            "starts_with",
            "hello",
            "startsWith(lowerUTF8(toString(first_message)), "
            "lowerUTF8(toString(%(session_having_1)s)))",
            "hello",
        ),
        (
            "last_message",
            "ends_with",
            "bye",
            "endsWith(lowerUTF8(toString(last_message)), "
            "lowerUTF8(toString(%(session_having_1)s)))",
            "bye",
        ),
        (
            "first_message",
            "is_null",
            None,
            "(first_message IS NULL OR first_message = '')",
            None,
        ),
        (
            "last_message",
            "is_not_null",
            None,
            "(last_message IS NOT NULL AND last_message != '')",
            None,
        ),
        # The filter panel sends string "equals"/"not equals" as in/not_in.
        (
            "first_message",
            "in",
            ["hello", "bye"],
            "first_message IN %(session_having_1)s",
            ("hello", "bye"),
        ),
        (
            "last_message",
            "not_in",
            ["zzz"],
            "last_message NOT IN %(session_having_1)s",
            ("zzz",),
        ),
        ("first_message", "in", [], "0 = 1", None),
        ("last_message", "not_in", [], "1 = 1", None),
        # Unsupported operators stay fail-closed, as in SessionListQueryBuilderV2.
        ("first_message", "greater_than", "x", "0 = 1", None),
    ],
)
def test_exact_session_message_filters_match_session_list_having_semantics(
    column_id,
    filter_op,
    filter_value,
    expected_sql,
    expected_param,
):
    analytics = _ExactEntityAnalytics()
    filters = [
        _time_filter(datetime(2026, 1, 1), datetime(2026, 1, 2)),
        {
            "column_id": column_id,
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": filter_op,
                "filter_value": filter_value,
            },
        },
    ]

    read_exact_session_system_graph(
        analytics=analytics,
        project_id="22222222-2222-4222-8222-222222222222",
        filters=filters,
        interval="hour",
        metric_id="session_count",
    )

    query, params, _settings = analytics.main_calls[0]
    assert expected_sql in query
    assert "argMin(rs.input, rs.start_time) AS first_message" in query
    assert "argMax(rs.input, rs.start_time) AS last_message" in query
    assert "span_attr_str['first_message']" not in query
    assert "span_attr_str['last_message']" not in query
    if expected_param is None:
        assert "session_having_1" not in params
    else:
        assert params["session_having_1"] == expected_param


def _message_filter(column_id: str, filter_op: str, filter_value) -> dict:
    return {
        "column_id": column_id,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


@pytest.mark.unit
def test_exact_session_graph_uses_weekly_buckets_beyond_three_months():
    analytics = _ExactEntityAnalytics()
    start = datetime(2026, 1, 1)
    end = datetime(2026, 5, 1)

    read_exact_session_system_graph(
        analytics=analytics,
        project_id="22222222-2222-4222-8222-222222222222",
        filters=[_time_filter(start, end)],
        interval="day",
        metric_id="session_count",
    )

    query, _params, _settings = analytics.main_calls[0]
    assert "toMonday(session_start) AS time_bucket" in query


class _SessionContextAnalytics(_ExactEntityAnalytics):
    def execute(self, query, params, *, timeout_ms, settings):
        if "toUnixTimestamp64Nano(now64" in query:
            return SimpleNamespace(
                data=[{"version_ceiling": 900}],
                columns=["version_ceiling"],
            )
        if "max(toUnixTimestamp64Micro(version))" in query:
            return SimpleNamespace(
                data=[{"version_ceiling": 901}],
                columns=["version_ceiling"],
            )
        self.main_calls.append((query, dict(params), dict(settings)))
        if "SELECT DISTINCT trace_id" in query and params.get("candidate_trace_ids"):
            return SimpleNamespace(
                data=[
                    {"trace_id": trace_id} for trace_id in params["candidate_trace_ids"]
                ],
                columns=["trace_id"],
            )
        return SimpleNamespace(
            data=[],
            columns=["time_bucket", "value", "primary_traffic"],
        )


def _assert_session_membership_sql(query, params, start, end):
    assert "SELECT DISTINCT toString(candidate_member.trace_id) AS trace_id" in query
    assert "AS snapshot_members" in query
    assert "start_time >= %(snapshot_scan_start_date)s" in query
    assert "start_time < %(snapshot_scan_end_date)s" in query
    assert (
        "snapshot_members.start_time >= fromUnixTimestamp64Micro(%(snapshot_start_date_us)s)"
        in query
    )
    assert (
        "snapshot_members.start_time < fromUnixTimestamp64Micro(%(snapshot_end_date_us)s)"
        in query
    )
    assert "FROM (" in query and "AS selected_sessions" in query
    assert "argMin(rs.input, rs.start_time) AS first_message" in query
    assert "session_duration >= %(session_having_1)s" in query
    assert (
        "positionUTF8(lowerUTF8(toString(first_message)), "
        "lowerUTF8(toString(%(session_having_2)s))) > 0" in query
    )
    assert "rs.trace_session_id, ts_remap.survivor_id) IN" in query
    assert "span_attr_str['first_message']" not in query
    assert params["snapshot_start_date"] == start
    assert params["snapshot_end_date"] == end
    assert params["snapshot_scan_start_date"] == start
    assert params["snapshot_scan_end_date"] == end
    assert params["session_having_1"] == 5
    assert params["session_having_2"] == "hello"


class _ScoreRows:
    def __init__(self, rows):
        self.rows = rows

    def order_by(self, *_args):
        return self

    def values(self, *_args):
        return self

    def iterator(self, *, chunk_size):
        assert chunk_size > 0
        return iter(self.rows)


class _ScoreManager:
    def __init__(self, row):
        self.row = row

    def filter(self, **kwargs):
        created_at = self.row["created_at"]
        rows = (
            [self.row]
            if kwargs["created_at__gte"] <= created_at < kwargs["created_at__lt"]
            else []
        )
        return _ScoreRows(rows)


class _ScoreListManager:
    def __init__(self, rows):
        self.rows = list(rows)

    def filter(self, **kwargs):
        return _ScoreRows(
            [
                row
                for row in self.rows
                if kwargs["created_at__gte"]
                <= row["created_at"]
                < kwargs["created_at__lt"]
            ]
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("namespace", "reader_name"),
    [
        ("observe-eval-graph", "read_exact_eval_graph"),
        ("observe-annotation-graph", "read_exact_annotation_graph"),
    ],
)
def test_exact_worker_forwards_session_context_to_eval_annotation_reader(
    monkeypatch,
    namespace,
    reader_name,
):
    from tracer.services.trajectdb import exact_graph_reads, query_service
    from tracer.tasks import exact_aggregation

    captured = {}

    def reader(**kwargs):
        captured.update(kwargs)
        return {
            "metric_name": "metric",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }

    monkeypatch.setattr(exact_graph_reads, reader_name, reader)
    monkeypatch.setattr(query_service, "TrajectDbQueryService", lambda: object())
    monkeypatch.setattr(
        exact_aggregation,
        "_reauthorize_exact_observe_project",
        lambda _identity: None,
    )
    exact_aggregation._observe_payload(
        namespace,
        {
            "project_id": "22222222-2222-4222-8222-222222222222",
            "filters": _combined_session_filters(
                datetime(2026, 1, 1), datetime(2026, 3, 15)
            ),
            "interval": "day",
            "req_data_config": {"id": "55555555-5555-4555-8555-555555555555"},
            "observe_type": "trace",
            "aggregation_context": "session",
        },
    )

    assert captured["aggregation_context"] == "session"


@pytest.mark.unit
def test_exact_user_graph_uses_one_full_window_current_state_statement():
    from tracer.services.trajectdb import exact_graph_reads as exact_module

    analytics = _ExactEntityAnalytics()
    start = datetime(2026, 1, 1)
    end = datetime(2026, 3, 15)

    result = read_exact_user_system_graph(
        analytics=analytics,
        project_id="22222222-2222-4222-8222-222222222222",
        filters=[_time_filter(start, end)],
        interval="day",
        metric_id="active_users",
    )

    _assert_entity_output_partitions(analytics.main_calls, start, end)
    query, params, settings = analytics.main_calls[0]
    assert params["start_date"] == start
    assert params["end_date"] == end
    # Output and snapshot bounds are equal: every live snapshot trace already
    # belongs to this output. Replace recursive min-trace partition selection
    # with a full-hour ordered replay, then apply precise timestamps to the
    # winners — one scan of the window, and no FINAL merge over its parts.
    assert "candidate_trace_ids AS" not in query
    assert "HAVING min(start_time)" not in query
    assert "FROM spans FINAL" not in query
    assert query.count("FROM spans") == 1
    assert query.count("FROM latest_spans") == 1
    assert params["user_snapshot_scan_start"] == start
    assert params["user_snapshot_scan_end"] == end
    assert "fromUnixTimestamp64Micro(%(user_snapshot_start_us)s, 'UTC')" in query
    assert "fromUnixTimestamp64Micro(%(user_snapshot_end_us)s, 'UTC')" in query
    assert "HAVING latest_state.2 = 0" in query
    assert "GROUP BY end_user_id, trace_id" in query
    assert "FROM end_users AS dimension_user FINAL" in query
    assert "FROM user_rows" not in query
    assert "candidate_user_session_remap_target_new_ids AS" not in query
    assert "additional_table_filters" not in settings
    # The replay is in sort-key order, so this reader gets a thread budget
    # instead of the filter selector's single thread.
    assert (
        settings["max_threads"]
        == exact_module.settings.DASHBOARD_TRACE_READ_MAX_THREADS
    )
    assert settings["max_threads"] > exact_module.settings.FILTER_SELECTOR_MAX_THREADS
    assert settings["optimize_move_to_prewhere_if_final"] == 0
    assert settings["max_bytes_to_read"] == exact_module.EXACT_GRAPH_MAX_BYTES_TO_READ
    assert result["query_complete"] is True
    assert result["query_sampled"] is False


@pytest.mark.unit
def test_exact_user_graph_applies_entity_filters_after_full_window_aggregation():
    analytics = _ExactEntityAnalytics()
    start = datetime(2026, 1, 1)
    end = datetime(2026, 3, 15)
    filters = [
        _time_filter(start, end),
        {
            "column_id": "num_traces",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "number",
                "filter_op": "greater_than_or_equal",
                "filter_value": 10,
            },
        },
        {
            "column_id": "num_sessions",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "number",
                "filter_op": "between",
                "filter_value": [2, 20],
            },
        },
        {
            "column_id": "user_id",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "contains",
                "filter_value": "customer",
            },
        },
        {
            "column_id": "payload",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "map",
                "filter_op": "contains",
                "filter_value": {"kind": "vip"},
            },
        },
    ]

    result = read_exact_user_system_graph(
        analytics=analytics,
        project_id="22222222-2222-4222-8222-222222222222",
        filters=filters,
        interval="day",
        metric_id="active_users",
    )

    _assert_entity_output_partitions(analytics.main_calls, start, end)
    query, params, _settings = analytics.main_calls[0]
    assert "WHERE num_traces >= %(user_filter_1)s" in query
    assert "num_sessions BETWEEN %(user_filter_2_start)s" in query
    assert "positionCaseInsensitive(toString(user_id)" in query
    assert "JSONExtractRaw(attributes_extra" in query
    assert "span_attr_num['num_traces']" not in query
    assert "span_attr_num['num_sessions']" not in query
    assert "groupUniqArray(trace_id) AS user_trace_ids" not in query
    assert params["user_filter_1"] == 10
    assert params["user_filter_2_start"] == 2
    assert params["user_filter_2_end"] == 20
    assert result["query_complete"] is True
    assert result["query_sampled"] is False


