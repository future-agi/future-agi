"""A latency snapshot is served only when it is marked as the mean.

``observe-system-graph``, ``observe-session-system-graph`` and
``observe-user-system-graph`` snapshots live for up to 30 days. Their
identity carries ``payload_version`` (as the agent graph's does), so every
key derived from it - the snapshot key, the frozen-window alias, the refresh
lock and state - is new whenever the version moves. The global cache version
is not bumped, so unrelated namespaces (dashboards, eval, annotation, agent
graph) keep their snapshots.

A worker that computes the latency mean writes ``metric_statistic: "mean"``
into the payload it caches. During a rolling deploy an older worker can still
take a job keyed by the current identity (it ignores ``payload_version``) and
write no marker (built before the statistic was named). Any snapshot not
marked ``"mean"`` is a cache miss on every read, never served under the "avg"
label. Only latency needs that marker; every other series (cost and
durations are means too) is served with it or not.

A worker also writes the version it computes (``GRAPH_PAYLOAD_VERSION_FIELD``).
A snapshot of any series without the current one is a miss, and the field is
removed before a hit is served.
"""

from __future__ import annotations

from contextlib import nullcontext
from uuid import uuid4

import pytest

from tracer.services import exact_aggregation_cache
from tracer.services.clickhouse import graph_dispatch, session_graph
from tracer.services.clickhouse.graph_dispatch import (
    OBSERVE_ANNOTATION_GRAPH_PAYLOAD_VERSION,
    OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
)

pytestmark = pytest.mark.unit

PROJECT = str(uuid4())
ORG = str(uuid4())
# The session graph reads and schedules a snapshot only for a request that
# carries its workspace with its organization, as the view passes them.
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


class _Analytics:
    supports_per_query_read_settings = True


def _pending(**_):
    return graph_dispatch._pending_graph_payload("latency")


def test_trace_graph_identity_is_versioned(monkeypatch):
    calls = []

    def read_or_refresh(**call):
        calls.append(call)
        return _pending()

    monkeypatch.setattr(graph_dispatch, "_read_or_refresh_exact_graph", read_or_refresh)
    graph_dispatch.fetch_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_MODEL_FILTER],
        interval="day",
        metric_id="latency",
        organization_id=ORG,
    )
    assert calls
    for call in calls:
        assert call["namespace"] == "observe-system-graph"
        assert (
            call["identity"]["payload_version"] == OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION
        )


def test_trace_graph_background_schedule_identity_is_versioned(monkeypatch):
    scheduled = []
    monkeypatch.setattr(
        graph_dispatch, "_read_or_refresh_exact_graph", lambda **_: None
    )
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_raw_graph_seed",
        lambda **_: graph_dispatch._GraphReadUnaffordable(estimated_rows=None),
    )
    monkeypatch.setattr(
        graph_dispatch,
        "_schedule_unaffordable_graph_read",
        lambda **call: scheduled.append(call) or call["pending_payload"],
    )
    graph_dispatch.fetch_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_MODEL_FILTER],
        interval="day",
        metric_id="latency",
        organization_id=ORG,
    )
    (call,) = scheduled
    assert call["identity"]["payload_version"] == OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION


def test_annotation_graph_unaffordable_identity_is_versioned(monkeypatch):
    scheduled = []
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_raw_log_membership_read",
        lambda **_: graph_dispatch._GraphReadUnaffordable(estimated_rows=None),
    )
    monkeypatch.setattr(
        graph_dispatch,
        "_schedule_unaffordable_graph_read",
        lambda **call: scheduled.append(call) or call["pending_payload"],
    )
    label_id = str(uuid4())
    graph_dispatch.fetch_annotation_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_MODEL_FILTER],
        interval="day",
        req_data_config={"id": label_id, "output_type": "numeric"},
        observe_type="trace",
        organization_id=ORG,
    )
    (call,) = scheduled
    assert call["namespace"] == "observe-annotation-graph"
    assert (
        call["identity"]["payload_version"] == OBSERVE_ANNOTATION_GRAPH_PAYLOAD_VERSION
    )
    # The reader derives output_type from the label, so it is no cache key.
    assert call["identity"]["req_data_config"] == {"id": label_id}


def test_users_graph_identity_is_versioned(monkeypatch):
    calls = []

    def read_or_refresh(**call):
        calls.append(call)
        return _pending()

    monkeypatch.setattr(graph_dispatch, "_read_or_refresh_exact_graph", read_or_refresh)
    graph_dispatch.fetch_user_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[],
        interval="day",
        metric_id="latency",
        organization_id=ORG,
    )
    (call,) = calls
    assert call["namespace"] == "observe-user-system-graph"
    assert call["identity"]["payload_version"] == OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION


def test_session_graph_identity_is_versioned(monkeypatch):
    calls = []

    def read_or_schedule(namespace, identity, **call):
        calls.append((namespace, identity))
        return call["pending_payload"]

    monkeypatch.setattr(
        session_graph, "read_or_schedule_exact_snapshot", read_or_schedule
    )
    session_graph.fetch_session_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_MODEL_FILTER],
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": "latency"},
        organization_id=ORG,
        workspace_id=WORKSPACE,
    )
    ((namespace, identity),) = calls
    assert namespace == "observe-session-system-graph"
    assert identity["payload_version"] == OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION


@pytest.mark.parametrize(
    "namespace",
    [
        "observe-system-graph",
        "observe-session-system-graph",
        "observe-user-system-graph",
    ],
)
@pytest.mark.parametrize(
    "earlier",
    [None, 1, 3, 4, 5, 6, 7, 9],
    ids=[
        "unversioned",
        "median-v1",
        "whole-second-bounds-v3",
        "root-only-session-usage-v4",
        "weekly-month-long-window-v5",
        "bars-of-spans-v6",
        "session-message-in-v7",
        "latency-fallback-ttft-talk-v9",
    ],
)
def test_versioned_identity_never_reads_an_earlier_snapshot(namespace, earlier):
    base = {
        "project_id": PROJECT,
        "filters": [_MODEL_FILTER],
        "interval": "day",
        "metric_id": "latency",
        "organization_id": ORG,
    }
    legacy = base if earlier is None else {**base, "payload_version": earlier}
    versioned = {**base, "payload_version": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION}

    assert exact_aggregation_cache.snapshot_cache_key(
        namespace, versioned
    ) != exact_aggregation_cache.snapshot_cache_key(namespace, legacy)
    assert exact_aggregation_cache._observe_identity_alias_key(
        namespace, versioned
    ) != exact_aggregation_cache._observe_identity_alias_key(namespace, legacy)
    # The freezing boundary keeps the version in the identity it schedules.
    frozen = exact_aggregation_cache.normalize_exact_observe_identity(versioned)
    assert frozen["payload_version"] == OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION


@pytest.mark.parametrize(
    ("namespace", "reader", "module"),
    [
        (
            "observe-system-graph",
            "fetch_background_raw_system_metric_graph",
            "tracer.services.clickhouse.graph_dispatch",
        ),
        (
            "observe-session-system-graph",
            "read_exact_session_system_graph",
            "tracer.services.clickhouse.exact_graph_reads",
        ),
        (
            "observe-user-system-graph",
            "read_exact_user_system_graph",
            "tracer.services.clickhouse.exact_graph_reads",
        ),
    ],
)
def test_worker_ignores_the_version_key(monkeypatch, namespace, reader, module):
    import importlib

    from tracer.tasks import exact_aggregation

    received = []
    monkeypatch.setattr(
        importlib.import_module(module),
        reader,
        lambda **call: received.append(call) or {"ok": True},
    )
    monkeypatch.setattr(
        exact_aggregation, "_reauthorize_exact_observe_project", lambda _identity: None
    )
    monkeypatch.setattr(
        exact_aggregation, "_exact_observe_analytics", lambda: nullcontext("analytics")
    )
    payload = exact_aggregation._load_exact_payload(
        namespace,
        {
            "project_id": PROJECT,
            "filters": [],
            "interval": "day",
            "metric_id": "latency",
            "payload_version": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
        },
    )
    # The worker writes the statistic into the payload it caches: the marker
    # that tells readers this snapshot holds the latency mean.
    # (``_load_exact_payload`` is what refresh_exact_aggregation_snapshot
    # publishes.) It also writes the version it computes, and the exact system
    # graph that its window bounds were read at microsecond precision.
    expected = {
        "ok": True,
        "metric_statistic": "mean",
        graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD: (
            OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION
        ),
    }
    if namespace == "observe-system-graph":
        expected[graph_dispatch.EXACT_WINDOW_BOUNDS_FIELD] = (
            graph_dispatch.EXACT_WINDOW_BOUNDS_MICROSECOND
        )
    assert payload == expected
    (call,) = received
    assert "payload_version" not in call
    assert call["metric_id"] == "latency"


# ---------------------------------------------------------------------------
# Rolling deploy: an older worker can still pick up a refresh job keyed by the
# current identity. It ignores payload_version, computes its own latency
# statistic and caches it under the current key for up to 30 days, either
# unmarked or marked "median". Only a latency snapshot marked
# ``metric_statistic == "mean"`` is served; anything else is a cache miss.
# ---------------------------------------------------------------------------

_WINDOW_FILTER = {
    "column_id": "created_at",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": ["2026-06-01T00:00:00+00:00", "2026-06-08T00:00:00+00:00"],
    },
}
_OLD_WORKER_VALUE = 777.5
# Markers an older worker writes: none (before the statistic was named) or
# the retired median.
_STALE_MARKERS = [
    pytest.param({}, id="unmarked"),
    pytest.param({"metric_statistic": "median"}, id="median-marked"),
]


def _cached_payload(metric_id, **extra):
    # A current worker also marks microsecond window bounds and the version it
    # computes; the statistic guard is what most of these tests exercise.
    return {
        graph_dispatch.EXACT_WINDOW_BOUNDS_FIELD: (
            graph_dispatch.EXACT_WINDOW_BOUNDS_MICROSECOND
        ),
        graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD: (
            OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION
        ),
        "metric_name": metric_id,
        "data": [
            {
                "timestamp": "2026-06-01T00:00:00+00:00",
                "value": _OLD_WORKER_VALUE,
                "primary_traffic": 3,
                **(
                    {
                        "cost_coverage": {
                            "status": "complete",
                            "known_subtotal": _OLD_WORKER_VALUE * 3,
                            "known_fact_count": 3,
                            "unknown_fact_count": 0,
                        }
                    }
                    if metric_id == "cost"
                    else {}
                ),
            }
        ],
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
        **extra,
    }


@pytest.fixture
def clean_cache():
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


def _seed_cache_on_first_read(monkeypatch, module, payload):
    """Publish ``payload`` under exactly the identity the reader asks for,
    as a worker would have, just before the reader's first cache read."""

    real = module.read_or_schedule_exact_snapshot
    seeded = []

    def read(namespace, identity, **options):
        if not seeded:
            exact_aggregation_cache.publish_exact_snapshot(
                namespace,
                exact_aggregation_cache.normalize_exact_observe_identity(identity),
                payload,
            )
            seeded.append(namespace)
        return real(namespace, identity, **options)

    monkeypatch.setattr(module, "read_or_schedule_exact_snapshot", read)
    # A miss never reaches Temporal in these tests.
    monkeypatch.setattr(
        exact_aggregation_cache,
        "_configured_exact_aggregation_task_queue",
        lambda: None,
    )
    return seeded


def _trace_graph(monkeypatch, metric_id):
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_raw_graph_seed",
        lambda **_: graph_dispatch._GraphReadUnaffordable(estimated_rows=None),
    )
    monkeypatch.setattr(
        graph_dispatch,
        "_schedule_unaffordable_graph_read",
        lambda **call: call["pending_payload"],
    )
    return graph_dispatch.fetch_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_WINDOW_FILTER, _MODEL_FILTER],
        interval="day",
        metric_id=metric_id,
        organization_id=ORG,
    )


def _users_graph(monkeypatch, metric_id):
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_user_graph_read",
        lambda **_: graph_dispatch._GraphReadUnaffordable(estimated_rows=None),
    )
    monkeypatch.setattr(
        graph_dispatch,
        "_schedule_unaffordable_graph_read",
        lambda **call: call["pending_payload"],
    )
    return graph_dispatch.fetch_user_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_WINDOW_FILTER, _MODEL_FILTER],
        interval="day",
        metric_id=metric_id,
        organization_id=ORG,
    )


def _session_graph(monkeypatch, metric_id):
    del monkeypatch
    return session_graph.fetch_session_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_WINDOW_FILTER, _MODEL_FILTER],
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": metric_id},
        organization_id=ORG,
        workspace_id=WORKSPACE,
    )


_SURFACES = [
    pytest.param(graph_dispatch, _trace_graph, id="observe-system-graph"),
    pytest.param(graph_dispatch, _users_graph, id="observe-user-system-graph"),
    pytest.param(session_graph, _session_graph, id="observe-session-system-graph"),
]


def _served_values(payload):
    return [point.get("value") for point in payload.get("data") or []]


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize("marker", _STALE_MARKERS)
@pytest.mark.parametrize(("module", "read_graph"), _SURFACES)
def test_latency_snapshot_not_marked_mean_is_a_miss(
    monkeypatch, module, read_graph, marker
):
    seeded = _seed_cache_on_first_read(
        monkeypatch, module, _cached_payload("latency", **marker)
    )
    payload = read_graph(monkeypatch, "latency")

    assert seeded, "the reader never consulted the snapshot cache"
    assert _OLD_WORKER_VALUE not in _served_values(payload), payload
    assert payload.get("query_status") != "complete", payload
    assert payload.get("query_cached") is not True, payload
    # The public boundary still names the statistic of what it will serve.
    assert payload.get("metric_statistic") == "mean"


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize(("module", "read_graph"), _SURFACES)
def test_latency_snapshot_marked_mean_is_served(monkeypatch, module, read_graph):
    _seed_cache_on_first_read(
        monkeypatch,
        module,
        _cached_payload("latency", metric_statistic="mean"),
    )
    payload = read_graph(monkeypatch, "latency")

    assert payload.get("query_status") == "complete", payload
    assert payload.get("query_cached") is True
    assert _served_values(payload) == [_OLD_WORKER_VALUE]
    assert payload.get("metric_statistic") == "mean"


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize(("module", "read_graph"), _SURFACES)
def test_legacy_latency_snapshot_serves_utc_bucket(monkeypatch, module, read_graph):
    old = _cached_payload("latency", metric_statistic="mean")
    old["data"][0]["timestamp"] = "2026-06-01T00:00:00"
    _seed_cache_on_first_read(monkeypatch, module, old)

    payload = read_graph(monkeypatch, "latency")

    assert payload["query_cached"] is True
    assert payload["data"] == [
        {**old["data"][0], "timestamp": "2026-06-01T00:00:00+00:00"}
    ]


@pytest.mark.usefixtures("clean_cache")
def test_legacy_eval_chart_series_list_snapshot_serves_utc_buckets():
    # The eval chart caches one series per choice as a list, not a dict; an
    # older worker's naive buckets in every series are served as UTC.
    namespace = "observe-eval-chart-series"
    identity = {
        "project_id": PROJECT,
        "filters": [_WINDOW_FILTER],
        "interval": "day",
        "req_data_config": {"id": "quality", "type": "EVAL", "output_type": "CHOICES"},
        "eval_name": "quality",
        "organization_id": ORG,
    }
    old = []
    for choice, stamp in (
        ("good", "2026-06-01T00:00:00"),
        ("bad", "2026-06-02T00:00:00"),
    ):
        series = _cached_payload("quality", name=choice)
        series["data"][0]["timestamp"] = stamp
        old.append(series)
    exact_aggregation_cache.publish_exact_snapshot(namespace, identity, old)

    served = exact_aggregation_cache.read_exact_snapshot(namespace, identity)

    assert isinstance(served, list) and len(served) == 2
    assert all(series["query_cached"] is True for series in served)
    assert [series["name"] for series in served] == ["good", "bad"]
    assert [series["data"] for series in served] == [
        [{**old[0]["data"][0], "timestamp": "2026-06-01T00:00:00+00:00"}],
        [{**old[1]["data"][0], "timestamp": "2026-06-02T00:00:00+00:00"}],
    ]


@pytest.mark.usefixtures("clean_cache")
def test_eval_chart_series_list_snapshot_is_served_without_a_refresh(
    monkeypatch, queue_accepts_without_running
):
    # The eval chart worker caches a list of series. It must pass the read
    # guards and be served from the cache, not counted as a miss.
    series = [
        _cached_payload(
            "quality",
            name=choice,
            id="quality",
            **{
                graph_dispatch.EVAL_CHOICE_DENOMINATOR_FIELD: (
                    graph_dispatch.EVAL_CHOICE_DENOMINATOR_COMPLETED
                )
            },
        )
        for choice in ("good", "bad")
    ]
    seeded = _seed_before_first_read(monkeypatch, graph_dispatch, series)

    served = graph_dispatch.fetch_eval_chart_series_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_WINDOW_FILTER],
        interval="day",
        req_data_config={"id": "quality", "type": "EVAL", "output_type": "CHOICES"},
        eval_name="quality",
        organization_id=ORG,
    )

    assert seeded == ["observe-eval-chart-series"]
    assert queue_accepts_without_running == []
    assert isinstance(served, list) and len(served) == 2
    assert [item["name"] for item in served] == ["good", "bad"]
    assert all(item["query_cached"] is True for item in served)
    assert all(item["query_status"] == "complete" for item in served)
    assert all(
        graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD not in item for item in served
    )


@pytest.mark.parametrize(
    ("namespace", "metric_id"),
    [
        ("observe-agent-graph", None),
        ("observe-all-system-graphs", None),
        ("observe-system-graph", "cost"),
        ("observe-user-system-graph", "avg_cost_per_user"),
    ],
)
def test_only_the_eval_chart_accepts_a_list_snapshot(namespace, metric_id):
    # A list is the eval chart's own shape; the money-carrying graphs keep
    # treating it as a miss.
    series = [_cached_payload("quality", name="good")]

    assert graph_dispatch._snapshot_has_monetary_coverage(
        "observe-eval-chart-series", "quality", series
    )
    assert not graph_dispatch._snapshot_has_monetary_coverage(
        namespace, metric_id, series
    )


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize("metric_id", ["tokens", "cost"])
@pytest.mark.parametrize(("module", "read_graph"), _SURFACES)
def test_non_latency_snapshot_without_a_marker_is_still_served(
    monkeypatch, module, read_graph, metric_id
):
    # The statistic marker is required only for latency. Cost must still
    # carry the independent monetary-coverage companion seeded by the helper.
    _seed_cache_on_first_read(monkeypatch, module, _cached_payload(metric_id))
    payload = read_graph(monkeypatch, metric_id)

    assert payload.get("query_status") == "complete", payload
    assert _served_values(payload) == [_OLD_WORKER_VALUE]


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize("read_graph", [_trace_graph, _users_graph])
def test_price_only_cost_snapshot_is_a_miss(monkeypatch, read_graph):
    old = _cached_payload("cost", metric_statistic="mean")
    del old["data"][0]["cost_coverage"]
    _seed_cache_on_first_read(monkeypatch, graph_dispatch, old)
    payload = read_graph(monkeypatch, "cost")

    assert payload.get("query_status") != "complete", payload
    assert _OLD_WORKER_VALUE not in _served_values(payload)
    assert payload.get("query_cached") is not True


# ---------------------------------------------------------------------------
# A worker writes the version it computes into the payload. Every other marker
# of the snapshots below is the current one, as an older worker writes them.
# ---------------------------------------------------------------------------

_OLDER_WORKER_VERSIONS = [
    pytest.param(None, id="no-version"),
    pytest.param(OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION - 1, id="earlier-version"),
]


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize("computed", _OLDER_WORKER_VERSIONS)
@pytest.mark.parametrize(("module", "read_graph"), _SURFACES)
def test_snapshot_an_older_worker_computed_is_a_miss(
    monkeypatch, module, read_graph, computed
):
    old = _cached_payload("latency", metric_statistic="mean")
    if computed is None:
        del old[graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD]
    else:
        old[graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD] = computed
    seeded = _seed_cache_on_first_read(monkeypatch, module, old)

    payload = read_graph(monkeypatch, "latency")

    assert seeded, "the reader never consulted the snapshot cache"
    assert _OLD_WORKER_VALUE not in _served_values(payload), payload
    assert payload.get("query_status") != "complete", payload
    assert payload.get("query_cached") is not True, payload


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize("metric_id", ["latency", "tokens"])
@pytest.mark.parametrize(("module", "read_graph"), _SURFACES)
def test_the_computed_version_is_removed_before_a_hit_is_served(
    monkeypatch, module, read_graph, metric_id
):
    current = _cached_payload(metric_id, metric_statistic="mean")
    _seed_cache_on_first_read(monkeypatch, module, current)

    payload = read_graph(monkeypatch, metric_id)

    assert payload.get("query_status") == "complete", payload
    assert _served_values(payload) == [_OLD_WORKER_VALUE]
    assert graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD not in payload


@pytest.mark.parametrize(
    ("namespace", "payload"),
    [
        ("observe-system-graph", {"data": []}),
        ("observe-session-system-graph", {"data": []}),
        ("observe-user-system-graph", {"data": []}),
        ("observe-eval-graph", {"data": []}),
        ("observe-eval-chart-series", [{"name": "good"}, {"name": "bad"}]),
        ("observe-annotation-graph", {"data": []}),
    ],
)
def test_every_graph_keyed_by_the_version_carries_the_one_computed(namespace, payload):
    assert not graph_dispatch._snapshot_has_current_version(namespace, payload)

    stamped = graph_dispatch.stamp_graph_payload_version(namespace, payload)

    assert graph_dispatch._snapshot_has_current_version(namespace, stamped)
    assert graph_dispatch._without_graph_payload_version(stamped) == payload


@pytest.mark.parametrize(
    "computed",
    [
        pytest.param(None, id="no-version"),
        # What a worker before the annotation version stamped.
        pytest.param(7, id="pre-annotation-version"),
    ],
)
def test_annotation_snapshot_an_older_worker_computed_is_a_miss(computed):
    old = {"data": []}
    if computed is not None:
        old[graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD] = computed

    assert not graph_dispatch._snapshot_has_current_version(
        "observe-annotation-graph", old
    )

    stamped = graph_dispatch.stamp_graph_payload_version(
        "observe-annotation-graph", {"data": []}
    )
    assert (
        stamped[graph_dispatch.GRAPH_PAYLOAD_VERSION_FIELD]
        == OBSERVE_ANNOTATION_GRAPH_PAYLOAD_VERSION
    )
    assert graph_dispatch._snapshot_has_current_version(
        "observe-annotation-graph", stamped
    )


def test_the_agent_graph_keeps_its_own_version():
    payload = {"nodes": []}

    stamped = graph_dispatch.stamp_graph_payload_version("observe-agent-graph", payload)

    assert stamped is payload
    assert graph_dispatch._snapshot_has_current_version("observe-agent-graph", payload)


# ---------------------------------------------------------------------------
# The same guard with the task queue ENABLED. The tests above pin the queue
# to None, which returns before the scheduler reads the cache a second time
# (after enqueueing a refresh). With a real queue that second read is where a
# rejected snapshot came back: the old worker's value is still in the cache
# while the new job runs, and it was served as complete and cached.
# ``fetch_session_graph_ch`` always takes that path; trace and users take it
# when the read is scheduled as too big for the interactive wall, and on an
# explicit refresh.
# ---------------------------------------------------------------------------


@pytest.fixture
def queue_accepts_without_running(monkeypatch):
    """A configured queue whose worker took the job but has not published."""

    from types import SimpleNamespace

    from tracer.tasks import exact_aggregation

    enqueued = []
    monkeypatch.setattr(
        exact_aggregation_cache,
        "_configured_exact_aggregation_task_queue",
        lambda: "exact-aggregation",
    )

    def apply_async(**call):
        enqueued.append(call["kwargs"])
        return SimpleNamespace(id=f"workflow-{len(enqueued)}")

    monkeypatch.setattr(
        exact_aggregation.refresh_exact_aggregation_snapshot,
        "apply_async",
        apply_async,
    )
    return enqueued


def _seed_before_first_read(monkeypatch, module, payload):
    """Like ``_seed_cache_on_first_read`` but leaves the task queue alone."""

    real = module.read_or_schedule_exact_snapshot
    seeded = []

    def read(namespace, identity, **options):
        if not seeded:
            exact_aggregation_cache.publish_exact_snapshot(
                namespace,
                exact_aggregation_cache.normalize_exact_observe_identity(identity),
                payload,
            )
            seeded.append(namespace)
        return real(namespace, identity, **options)

    monkeypatch.setattr(module, "read_or_schedule_exact_snapshot", read)
    return seeded


def _scheduled_trace_graph(monkeypatch, metric_id, *, refresh=False):
    # Too big for the interactive wall: the REAL _schedule_unaffordable_graph_read
    # hands it to the background lane.
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_raw_graph_seed",
        lambda **_: graph_dispatch._GraphReadUnaffordable(estimated_rows=None),
    )
    return graph_dispatch.fetch_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_WINDOW_FILTER, _MODEL_FILTER],
        interval="day",
        metric_id=metric_id,
        organization_id=ORG,
        refresh=refresh,
    )


def _refreshed_trace_graph(monkeypatch, metric_id):
    # The user presses refresh on an interactive-sized read.
    del monkeypatch
    return graph_dispatch.fetch_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_WINDOW_FILTER, _MODEL_FILTER],
        interval="day",
        metric_id=metric_id,
        organization_id=ORG,
        refresh=True,
    )


def _scheduled_users_graph(monkeypatch, metric_id, *, refresh=False):
    monkeypatch.setattr(
        graph_dispatch,
        "_affordable_user_graph_read",
        lambda **_: graph_dispatch._GraphReadUnaffordable(estimated_rows=None),
    )
    return graph_dispatch.fetch_user_system_metric_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_WINDOW_FILTER, _MODEL_FILTER],
        interval="day",
        metric_id=metric_id,
        organization_id=ORG,
        refresh=refresh,
    )


def _refreshed_users_graph(monkeypatch, metric_id):
    return _scheduled_users_graph(monkeypatch, metric_id, refresh=True)


def _queued_session_graph(monkeypatch, metric_id, *, refresh=False):
    del monkeypatch
    return session_graph.fetch_session_graph_ch(
        analytics=_Analytics(),
        project_id=PROJECT,
        filters=[_WINDOW_FILTER, _MODEL_FILTER],
        interval="day",
        req_data_config={"type": "SYSTEM_METRIC", "id": metric_id},
        organization_id=ORG,
        workspace_id=WORKSPACE,
        refresh=refresh,
    )


def _refreshed_session_graph(monkeypatch, metric_id):
    return _queued_session_graph(monkeypatch, metric_id, refresh=True)


_QUEUED_SURFACES = [
    pytest.param(session_graph, _queued_session_graph, id="session"),
    pytest.param(session_graph, _refreshed_session_graph, id="session-refresh"),
    pytest.param(graph_dispatch, _scheduled_trace_graph, id="trace-scheduled"),
    pytest.param(graph_dispatch, _refreshed_trace_graph, id="trace-refresh"),
    pytest.param(graph_dispatch, _scheduled_users_graph, id="users-scheduled"),
    pytest.param(graph_dispatch, _refreshed_users_graph, id="users-refresh"),
]


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize("marker", _STALE_MARKERS)
@pytest.mark.parametrize(("module", "read_graph"), _QUEUED_SURFACES)
def test_old_worker_latency_is_not_served_while_a_refresh_is_queued(
    monkeypatch, queue_accepts_without_running, module, read_graph, marker
):
    seeded = _seed_before_first_read(
        monkeypatch, module, _cached_payload("latency", **marker)
    )
    payload = read_graph(monkeypatch, "latency")

    assert seeded, "the reader never consulted the snapshot cache"
    # The refresh really was handed to the queue, so the post-enqueue re-read
    # (not the first, already guarded, read) decided what was served.
    assert [job["namespace"] for job in queue_accepts_without_running] == seeded
    assert _OLD_WORKER_VALUE not in _served_values(payload), payload
    assert payload.get("query_status") != "complete", payload
    assert payload.get("query_cached") is not True, payload
    assert payload.get("query_refreshing") is True, payload
    assert payload.get("metric_statistic") == "mean"


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize(
    ("module", "read_graph"),
    [
        pytest.param(session_graph, _refreshed_session_graph, id="session-refresh"),
        pytest.param(graph_dispatch, _refreshed_trace_graph, id="trace-refresh"),
        pytest.param(graph_dispatch, _refreshed_users_graph, id="users-refresh"),
    ],
)
def test_mean_snapshot_is_still_served_while_its_refresh_is_queued(
    monkeypatch, queue_accepts_without_running, module, read_graph
):
    _seed_before_first_read(
        monkeypatch,
        module,
        _cached_payload("latency", metric_statistic="mean"),
    )
    payload = read_graph(monkeypatch, "latency")

    assert queue_accepts_without_running, "no refresh was enqueued"
    assert payload.get("query_status") == "complete", payload
    assert payload.get("query_cached") is True
    assert payload.get("query_refreshing") is True
    assert _served_values(payload) == [_OLD_WORKER_VALUE]


@pytest.mark.usefixtures("clean_cache")
@pytest.mark.parametrize(("module", "read_graph"), _QUEUED_SURFACES)
def test_non_latency_snapshot_is_still_served_while_a_refresh_is_queued(
    monkeypatch, queue_accepts_without_running, module, read_graph
):
    _seed_before_first_read(monkeypatch, module, _cached_payload("tokens"))
    payload = read_graph(monkeypatch, "tokens")

    assert payload.get("query_status") == "complete", payload
    assert _served_values(payload) == [_OLD_WORKER_VALUE]


@pytest.mark.usefixtures("clean_cache")
def test_old_value_carried_into_a_refreshed_window_is_not_served(
    queue_accepts_without_running,
):
    """An explicit refresh of a rolling window moves it forward and carries the
    prior window's snapshot into the new key so the chart stays visible. A
    carried old-worker latency must be rejected there too."""

    from django.core.cache import cache

    namespace = "observe-session-system-graph"
    identity = {
        "project_id": PROJECT,
        "organization_id": ORG,
        # No time filter: the default window is frozen once per alias.
        "filters": [_MODEL_FILTER],
        "interval": "day",
        "metric_id": "latency",
        "payload_version": OBSERVE_SYSTEM_GRAPH_PAYLOAD_VERSION,
    }
    prior = exact_aggregation_cache.normalize_exact_observe_identity(identity)
    for item in prior["filters"]:
        if item["column_id"] == "created_at":
            item["filter_config"]["filter_value"] = [
                "2026-05-01T00:00:00+00:00",
                "2026-05-31T00:00:00+00:00",
            ]
    cache.set(
        exact_aggregation_cache._observe_identity_alias_key(namespace, identity),
        prior,
    )
    exact_aggregation_cache.publish_exact_snapshot(
        namespace, prior, _cached_payload("latency")
    )

    from tracer.services.clickhouse.graph_metric_statistic import (
        snapshot_names_its_statistic,
    )

    payload = exact_aggregation_cache.read_or_schedule_exact_snapshot(
        namespace,
        identity,
        refresh=True,
        pending_payload=graph_dispatch._pending_graph_payload("latency"),
        accept_snapshot=lambda cached: snapshot_names_its_statistic(
            namespace, "latency", cached
        ),
    )

    (job,) = queue_accepts_without_running
    # The window moved: the refresh runs for a new frozen identity.
    assert job["identity"] != prior
    assert _OLD_WORKER_VALUE not in _served_values(payload), payload
    assert payload.get("query_status") != "complete", payload
    assert payload.get("query_cached") is not True, payload
