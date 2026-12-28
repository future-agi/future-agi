"""Error Feed list Activity (7d): the API owns 7 UTC daily buckets and their total."""

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from tracer.models.trace_error_analysis import ClusterSource, TraceErrorGroup
from tracer.queries import feed
from tracer.serializers.feed import (
    FeedDetailCoreSerializer,
    FeedListItemSerializer,
    FeedListResponseSerializer,
    FeedListRowSerializer,
)
from tracer.tests.test_feed_f6_memberships import _create_eval_member

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)
LIST_URL = "/tracer/feed/issues/"
WINDOW_DAYS = [
    f"2026-12-{day}T00:00:00Z" for day in ("18", "19", "20", "21", "22", "23", "24")
]


@pytest.fixture
def entitled(monkeypatch):
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)


@contextmanager
def _no_clickhouse_enrichment():
    with (
        patch.object(feed, "_fetch_users_affected_batch", return_value={}),
        patch.object(feed, "_fetch_sessions_batch", return_value={}),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
    ):
        yield


def _cluster(project, cluster_id: str, *, unique_traces: int = 1) -> TraceErrorGroup:
    return TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_id,
        source=ClusterSource.SCANNER,
        issue_group="Tool Failures",
        error_type="legacy",
        error_count=unique_traces,
        total_events=unique_traces,
        unique_traces=unique_traces,
    )


def _member(cluster: TraceErrorGroup, at: datetime) -> None:
    _create_eval_member(cluster, trace_id=uuid.uuid4(), created_at=at)


def _frozen_list(project) -> dict[str, dict]:
    """Serialized list rows keyed by cluster_id, with the clock at NOW."""
    with (
        patch("django.utils.timezone.now", return_value=NOW),
        _no_clickhouse_enrichment(),
    ):
        result = feed.list_clusters([str(project.id)], limit=50)
    data = FeedListResponseSerializer(result).data
    return {row["cluster_id"]: row for row in data["data"]}


def _values(row: dict) -> list[int]:
    return [point["value"] for point in row["trends"]]


@pytest.fixture
def seeded(observe_project):
    busy = _cluster(observe_project, "ACT-BUSY", unique_traces=50)
    for _ in range(2):
        _member(busy, NOW - timedelta(minutes=30))

    stale = _cluster(observe_project, "ACT-STALE")
    for days in range(8, 14):
        _member(stale, NOW - timedelta(days=days))

    edges = _cluster(observe_project, "ACT-EDGES")
    _member(edges, datetime(2026, 12, 18, 0, 30, tzinfo=UTC))
    _member(edges, datetime(2026, 12, 17, 23, 30, tzinfo=UTC))

    late = _cluster(observe_project, "ACT-LATE")
    # Evening of Dec 23 in New York, Dec 24 in UTC.
    _member(late, datetime(2026, 12, 24, 1, 0, tzinfo=UTC))
    # Future-dated by clock skew.
    _member(late, datetime(2026, 12, 25, 0, 10, tzinfo=UTC))

    return {"busy": busy, "stale": stale, "edges": edges, "late": late}


def test_events_7d_is_the_week_not_the_lifetime_trace_count(observe_project, seeded):
    row = _frozen_list(observe_project)["ACT-BUSY"]

    assert row["trace_count"] == 50
    assert row["events_7d"] == 2
    assert [point["timestamp"] for point in row["trends"]] == WINDOW_DAYS
    assert _values(row) == [0, 0, 0, 0, 0, 0, 2]
    assert all(point["users"] == 0 for point in row["trends"])


def test_every_row_sums_its_trends_to_events_7d(observe_project, seeded):
    rows = _frozen_list(observe_project)

    assert set(rows) == {"ACT-BUSY", "ACT-STALE", "ACT-EDGES", "ACT-LATE"}
    for row in rows.values():
        assert len(row["trends"]) == 7
        assert [point["timestamp"] for point in row["trends"]] == WINDOW_DAYS
        assert sum(_values(row)) == row["events_7d"]


def test_issue_quiet_for_a_week_gets_seven_zero_points(observe_project, seeded):
    row = _frozen_list(observe_project)["ACT-STALE"]

    assert row["events_7d"] == 0
    assert _values(row) == [0] * 7


def test_window_starts_at_utc_midnight_six_days_ago(observe_project, seeded):
    row = _frozen_list(observe_project)["ACT-EDGES"]

    assert _values(row) == [1, 0, 0, 0, 0, 0, 0]
    assert row["events_7d"] == 1


def test_buckets_are_utc_days_and_future_rows_are_dropped(observe_project, seeded):
    row = _frozen_list(observe_project)["ACT-LATE"]

    assert _values(row) == [0, 0, 0, 0, 0, 0, 1]
    assert row["events_7d"] == 1


def test_detail_keeps_sparse_14_day_trends_and_no_events_7d(observe_project, seeded):
    busy = seeded["busy"]
    with (
        patch("django.utils.timezone.now", return_value=NOW),
        _no_clickhouse_enrichment(),
    ):
        detail = feed.get_cluster_detail(busy.cluster_id, [str(observe_project.id)])

    assert detail is not None
    row = FeedDetailCoreSerializer(detail).data["row"]
    assert "events_7d" not in row
    assert row["trends"] == [
        {"timestamp": "2026-12-24T00:00:00Z", "value": 2, "users": 0}
    ]


def test_events_7d_is_a_list_only_field(observe_project, seeded):
    with (
        patch("django.utils.timezone.now", return_value=NOW),
        _no_clickhouse_enrichment(),
    ):
        result = feed.list_clusters([str(observe_project.id)], limit=50)
    listed = next(r for r in result.data if r.cluster_id == "ACT-BUSY")

    assert FeedListItemSerializer(listed).data["events_7d"] == 2
    assert "events_7d" not in FeedListRowSerializer(listed).data


def test_trends_window_is_one_query(observe_project, seeded, django_assert_num_queries):
    pks = [str(seeded["busy"].pk), str(seeded["edges"].pk)]
    with (
        patch("django.utils.timezone.now", return_value=NOW),
        django_assert_num_queries(1),
    ):
        trends = feed._fetch_trends_batch(pks, days=7, whole_utc_days=True)

    assert [p.value for p in trends[pks[0]]] == [0, 0, 0, 0, 0, 0, 2]
    assert [p.value for p in trends[pks[1]]] == [1, 0, 0, 0, 0, 0, 0]


def test_list_endpoint_serves_events_7d_and_seven_utc_days(
    auth_client, observe_project, entitled
):
    cluster = _cluster(observe_project, "ACT-WIRE", unique_traces=50)
    now = timezone.now()
    for _ in range(2):
        _member(cluster, now)

    with _no_clickhouse_enrichment():
        response = auth_client.get(LIST_URL, {"project_id": str(observe_project.id)})

    assert response.status_code == 200, response.data
    row = response.data["result"]["data"][0]
    assert row["trace_count"] == 50
    assert row["events_7d"] == 2
    assert sum(point["value"] for point in row["trends"]) == row["events_7d"]
    days = [
        datetime.fromisoformat(point["timestamp"].replace("Z", "+00:00"))
        for point in row["trends"]
    ]
    assert len(days) == 7
    assert all(day.utcoffset() == timedelta(0) for day in days)
    assert all(day == day.replace(hour=0, minute=0, second=0) for day in days)
    steps = [b - a for a, b in zip(days, days[1:], strict=False)]
    assert steps == [timedelta(days=1)] * 6
