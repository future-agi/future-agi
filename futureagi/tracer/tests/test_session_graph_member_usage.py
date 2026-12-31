"""Sessions cost and token charts sum every live member span, as the list does.

Roots still define a session's latency, trace count and error flags. The charts
are read from sessions stored on the test's TrajectDB, whose child spans use
more than their roots, so a chart of the roots alone shows other numbers. The
worker tests below cover what happens when another read of the same sessions is
already running.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from django.core.cache import cache

from tracer.services.exact_aggregation_cache import (
    ExactRefreshBusy,
)
from tracer.services.trajectdb import exact_graph_reads as graph
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers.deletes import delete_spans
from tracer.tests._tdb_doubles import AnsweringClient
from tracer.tests._tdb_seed import seed_spans

pytestmark = pytest.mark.unit
PROJECT = "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 8, 28, 22, 36, 52)
END = datetime(2026, 9, 5, 6, 59, 59)
DAY = datetime(2026, 8, 30, tzinfo=UTC)
LATER_DAY = DAY + timedelta(days=2)
EMPTY_DAY = DAY + timedelta(days=1)


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _window():
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START, END],
        },
    }


def _system(column, op, value, filter_type="number"):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": filter_type,
            "filter_op": op,
            "filter_value": value,
        },
    }


# ---------------------------------------------------------------------------
# The charts' numbers
# ---------------------------------------------------------------------------


def _span(project, trace, session, *, at, seconds, tokens, cost, **overrides):
    prompt, completion = tokens
    return {
        "id": uuid4().hex[:16],
        "project_id": project,
        "trace_id": trace,
        "trace_session_id": session,
        "name": "turn",
        "observation_type": "llm",
        "status": "OK",
        "start_time": at,
        "end_time": at + timedelta(seconds=seconds),
        "latency_ms": seconds * 1000,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "cost": cost,
        **overrides,
    }


def _seed_sessions():
    """Two sessions on ``DAY`` and one on ``LATER_DAY``. The first has two
    traces, and a child span that uses more than both roots."""
    project = str(uuid4())
    long, short, late = (str(uuid4()) for _ in range(3))
    first_trace = str(uuid4())
    at = DAY + timedelta(hours=10)
    deleted = _span(project, first_trace, long, at=at, seconds=1, tokens=(500, 500), cost=9)
    seed_spans(
        [
            _span(
                project, first_trace, long, at=at, seconds=1, tokens=(10, 5), cost=0.1,
                id="root", status="ERROR",
            ),
            _span(
                project, first_trace, long, at=at, seconds=1, tokens=(20, 7), cost=0.2,
                parent_span_id="root",
            ),
            deleted,
            _span(
                project, str(uuid4()), long, at=at + timedelta(minutes=1), seconds=3,
                tokens=(1, 1), cost=0.3,
            ),
            _span(
                project, str(uuid4()), short, at=at, seconds=4, tokens=(4, 2), cost=0.4
            ),
            _span(
                project, str(uuid4()), late, at=at + timedelta(days=2), seconds=1,
                tokens=(2, 1), cost=0.75,
            ),
            # Another project's session of the same day.
            _span(
                str(uuid4()), str(uuid4()), str(uuid4()), at=at, seconds=9,
                tokens=(900, 900), cost=9,
            ),
        ]
    )  # fmt: skip
    delete_spans([(project, first_trace, deleted["id"])])
    return project


def _read(project, metric_id, filters=(), analytics=None, **limits):
    return graph.read_exact_session_system_graph(
        analytics=analytics or TrajectDbQueryService(),
        project_id=project,
        filters=[_window(), *filters],
        interval="day",
        metric_id=metric_id,
        **limits,
    )


def _points(result):
    return {
        datetime.fromisoformat(point["timestamp"]): point for point in result["data"]
    }


@pytest.mark.integration
@pytest.mark.parametrize(
    ("metric_id", "value"),
    [
        ("tokens", 50),
        ("total_tokens", 50),
        ("prompt_tokens", 35),
        ("input_tokens", 35),
        ("completion_tokens", 15),
        ("output_tokens", 15),
        ("cost", 0.5),
        ("total_cost", 1.0),
    ],
)
def test_cost_and_token_charts_read_the_member_sums(metric_id, value):
    result = _read(_seed_sessions(), metric_id)

    assert result["query_complete"] is True
    point = _points(result)[DAY]
    assert point["value"] == pytest.approx(value)
    assert point["primary_traffic"] == 2


@pytest.mark.integration
@pytest.mark.parametrize(
    ("metric_id", "value"),
    [
        # The first session's roots took one and three seconds.
        ("latency", 3000),
        ("traffic", 2),
        ("session_count", 2),
        ("error_rate", 50),
        ("avg_duration", 33.5),
    ],
)
def test_other_charts_count_each_session_once(metric_id, value):
    point = _points(_read(_seed_sessions(), metric_id))[DAY]

    assert point["value"] == pytest.approx(value)
    assert point["primary_traffic"] == 2


@pytest.mark.integration
@pytest.mark.parametrize(
    ("metric_id", "value"), [("avg_traces_per_session", 1.5), ("total_traces_count", 3)]
)
def test_trace_count_charts_aggregate_the_session_trace_counts(metric_id, value):
    assert _points(_read(_seed_sessions(), metric_id))[DAY]["value"] == value


@pytest.mark.integration
@pytest.mark.parametrize(
    ("metric_id", "usage_filter", "value"),
    [
        # Its roots alone cost 0.4 and used 17 tokens.
        ("latency", _system("total_cost", "less_than", 0.5), 4000),
        ("traffic", _system("total_tokens", "greater_than", 20), 1),
    ],
)
def test_a_usage_filter_compares_the_member_sums(metric_id, usage_filter, value):
    point = _points(_read(_seed_sessions(), metric_id, [usage_filter]))[DAY]

    assert point["value"] == value
    assert point["primary_traffic"] == 1


@pytest.mark.integration
@pytest.mark.parametrize("metric_id", ["cost", "total_cost"])
def test_a_bucket_with_an_unknown_session_cost_is_unknown(metric_id):
    project = _seed_sessions()
    seed_spans(
        [
            _span(
                project, str(uuid4()), str(uuid4()), at=DAY + timedelta(hours=11),
                seconds=1, tokens=(1, 1), cost=None,
                span_attributes={"fi.cost.kind": "unknown"},
            )
        ]
    )  # fmt: skip

    points = _points(_read(project, metric_id))

    assert points[DAY]["value"] is None
    assert points[DAY]["primary_traffic"] == 3
    assert points[LATER_DAY]["value"] == 0.75
    # A bucket with no session has a sum, 0, and no average.
    assert points[EMPTY_DAY]["value"] == (None if metric_id == "cost" else 0)
    assert points[EMPTY_DAY]["primary_traffic"] == 0


def test_a_null_token_value_is_never_published_as_unknown():
    client = AnsweringClient(
        lambda _sql, _params: [
            {"bucket_ns": int(DAY.timestamp()) * 10**9, "value": None, "traffic": 1}
        ]
    )

    result = _read(PROJECT, "total_tokens", analytics=TrajectDbQueryService(client))

    assert _points(result)[DAY]["value"] == 0
    assert _points(result)[DAY]["primary_traffic"] == 1


# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("wall_ms", [2_000, 60_000])
def test_the_statement_ends_with_the_time_the_caller_gave(wall_ms):
    client = AnsweringClient(lambda _sql, _params: [])

    _read(
        PROJECT, "total_cost", analytics=TrajectDbQueryService(client), wall_ms=wall_ms
    )

    (options,) = client.options
    assert options["deadline"].total_ms == wall_ms
    assert 0.9 * wall_ms <= options["timeout_seconds"] * 1000 <= wall_ms


# ---------------------------------------------------------------------------
# Worker outcome of a busy slot
# ---------------------------------------------------------------------------


def _run_worker(monkeypatch, outcome, *, start="started"):
    from tracer.tasks import exact_aggregation

    finished, published = [], []
    # The worker first promotes and admits its claim; "started" reaches the
    # read, "deferred" and anything else return before it.
    monkeypatch.setattr(exact_aggregation, "start_exact_refresh", lambda *_: start)
    # The lease-renewal thread renews through this between reads.
    monkeypatch.setattr(exact_aggregation, "activate_exact_refresh", lambda *_: True)
    monkeypatch.setattr(exact_aggregation, "refresh_claim_is_current", lambda *_: True)
    monkeypatch.setattr(
        exact_aggregation,
        "publish_exact_snapshot_for_refresh",
        lambda *args: published.append(args) or {"published": True},
    )
    monkeypatch.setattr(
        exact_aggregation,
        "finish_exact_refresh",
        lambda *args, succeeded: finished.append(succeeded),
    )

    def load(_namespace, _identity):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(exact_aggregation, "_load_exact_payload", load)
    worker = exact_aggregation.refresh_exact_aggregation_snapshot._original_func
    return worker, finished, published


def test_a_busy_slot_leaves_the_refresh_pending_not_failed(monkeypatch):
    worker, finished, published = _run_worker(
        monkeypatch, ExactRefreshBusy("session member usage read already running")
    )

    # No exception: the workflow does not fail.
    worker(
        namespace="observe-session-system-graph",
        identity={"project_id": PROJECT},
        refresh_token="token",
    )

    assert published == []
    # Released like a deferred admission: no failed state is recorded.
    assert finished == [True]


def test_a_successful_read_publishes_and_finishes_succeeded(monkeypatch):
    worker, finished, published = _run_worker(monkeypatch, {"data": []})

    worker(
        namespace="observe-session-system-graph",
        identity={"project_id": PROJECT},
        refresh_token="token",
    )

    assert len(published) == 1
    assert finished == [True]


@pytest.mark.parametrize(
    ("start", "expected"),
    [("deferred", [True]), ("not_current", [False]), ("error", [False])],
)
def test_an_unstarted_refresh_never_reads(monkeypatch, start, expected):
    # Busy and deferred both release without a failed state; a claim that is
    # not current or failed to start keeps the existing failed path.
    worker, finished, published = _run_worker(
        monkeypatch, AssertionError("must not read"), start=start
    )

    worker(
        namespace="observe-session-system-graph",
        identity={"project_id": PROJECT},
        refresh_token="token",
    )

    assert published == []
    assert finished == expected


def test_busy_retry_backoff_grows_caps_and_defers_reschedule(monkeypatch):
    from django.core.cache import cache

    from tracer.services import exact_aggregation_cache as cache_mod

    cache.clear()
    now = [1000.0]
    monkeypatch.setattr(cache_mod.time, "time", lambda: now[0])
    namespace = "observe-session-system-graph"
    identity = {"project_id": PROJECT, "metric_id": "total_cost"}

    delays = [
        cache_mod.record_exact_refresh_busy(namespace, identity) for _ in range(6)
    ]
    assert delays == [5, 10, 20, 40, 60, 60]

    # While cooling down, polls stay pending/running without enqueueing a workflow.
    enqueued = []
    monkeypatch.setattr(
        cache_mod, "_configured_exact_aggregation_task_queue", lambda: "exact"
    )
    monkeypatch.setattr(cache_mod, "exact_refresh_workers_ready", lambda _ns: True)
    monkeypatch.setattr(
        cache_mod,
        "_enqueue_exact_refresh",
        lambda *args: enqueued.append(args) or True,
    )

    cooling = cache_mod.read_or_schedule_exact_snapshot(
        namespace,
        identity,
        refresh=False,
        pending_payload={"data": []},
    )
    assert cooling["query_refreshing"] is True
    assert enqueued == []

    # Once the backoff window elapses, the next poll schedules a refresh again.
    now[0] += 61.0
    resumed = cache_mod.read_or_schedule_exact_snapshot(
        namespace,
        identity,
        refresh=False,
        pending_payload={"data": []},
    )
    assert resumed["query_refreshing"] is True
    assert len(enqueued) == 1
    cache.clear()


def test_busy_retry_backoff_resets_after_publish(monkeypatch):
    from django.core.cache import cache

    from tracer.services import exact_aggregation_cache as cache_mod

    cache.clear()
    namespace = "observe-session-system-graph"
    identity = {"project_id": PROJECT, "metric_id": "total_tokens"}

    assert cache_mod.record_exact_refresh_busy(namespace, identity) == 5
    assert cache_mod.record_exact_refresh_busy(namespace, identity) == 10

    monkeypatch.setattr(cache_mod, "_publish_fenced_snapshot", lambda *_a: True)
    published = cache_mod.publish_exact_snapshot_for_refresh(
        namespace,
        identity,
        {
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        },
        "token-1",
    )
    assert published is not None
    assert cache_mod.record_exact_refresh_busy(namespace, identity) == 5
    cache.clear()


def test_busy_worker_records_backoff_interval(monkeypatch):
    from tracer.tasks import exact_aggregation

    recorded = []
    monkeypatch.setattr(
        exact_aggregation,
        "record_exact_refresh_busy",
        lambda ns, ident: recorded.append((ns, ident)) or 5,
    )
    worker, finished, published = _run_worker(
        monkeypatch, ExactRefreshBusy("session member usage read already running")
    )

    worker(
        namespace="observe-session-system-graph",
        identity={"project_id": PROJECT},
        refresh_token="token",
    )

    assert recorded == [("observe-session-system-graph", {"project_id": PROJECT})]
    assert published == []
    assert finished == [True]
