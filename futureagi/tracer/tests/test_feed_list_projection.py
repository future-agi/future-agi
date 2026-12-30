"""Regression tests for feed list column projection and stats query count."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest


@dataclass
class _FakeUser:
    id: str
    email: str


@dataclass
class _FakeProject:
    id: str
    name: str


@dataclass
class _FakeCluster:
    pk: str
    cluster_id: str
    source: str
    title: str
    issue_category: str
    issue_group: str
    status: str
    status_origin: str
    status_revision: int
    status_changed_at: datetime | None
    escalation_state: dict
    priority: str
    severity_assessment_status: str
    severity_source: str
    severity_reason: str
    error_count: int
    unique_traces: int
    fix_layer: str | None
    first_seen: datetime | None
    last_seen: datetime | None
    project_id: str
    project: _FakeProject
    assignee_id: str | None
    assignee: _FakeUser | None
    external_issue_url: str | None
    external_issue_id: str | None
    rca_preview_head: str | None = None


class _FakeListQuerySet:
    def __init__(self, rows):
        self._rows = rows
        self.only_fields: tuple[str, ...] | None = None
        self.annotations: dict = {}

    def order_by(self, *args):
        return self

    def count(self):
        return len(self._rows)

    def only(self, *fields):
        self.only_fields = fields
        return self

    def annotate(self, **kwargs):
        self.annotations.update(kwargs)
        return self

    def __getitem__(self, item):
        if isinstance(item, slice):
            return self._rows[item]
        return self._rows[item]


class _FakeStatsQuerySet:
    def __init__(self, status_rows):
        self._status_rows = status_rows
        self.aggregate_called = False

    def filter(self, **kwargs):
        return self

    def values(self, *fields):
        return self

    def annotate(self, **kwargs):
        return self._status_rows

    def aggregate(self, **kwargs):
        self.aggregate_called = True
        raise AssertionError(
            "get_stats should not run a separate aggregate COUNT query"
        )

    def values_list(self, *fields, flat=False):
        raise AssertionError("get_stats should not list every cluster pk")


def _sample_cluster(pk: str, project_id: str) -> _FakeCluster:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return _FakeCluster(
        pk=pk,
        cluster_id=f"FEED-{pk}",
        source="scanner",
        title="Sample issue",
        issue_category="Tool Failures",
        issue_group="Tool Failures",
        status="for_review",
        status_origin="system",
        status_revision=1,
        status_changed_at=now,
        escalation_state={},
        priority="high",
        severity_assessment_status="assessed",
        severity_source="llm",
        severity_reason="reason",
        error_count=5,
        unique_traces=3,
        fix_layer="Tools",
        first_seen=now,
        last_seen=now,
        project_id=project_id,
        project=_FakeProject(id=project_id, name="Proj"),
        assignee_id="u1",
        assignee=_FakeUser(id="u1", email="a@example.com"),
        external_issue_url=None,
        external_issue_id=None,
    )


@pytest.mark.django_db
def test_get_stats_window_matches_list_for_same_time_range(project):
    """Status-tab counts and the list total must agree for one time window."""
    from django.utils import timezone

    from tracer.models.trace_error_analysis import (
        ClusterSource,
        FeedIssueStatus,
        TraceErrorGroup,
    )
    from tracer.queries import feed

    now = timezone.now()
    seeds = [
        ("K-WIN-1", FeedIssueStatus.ESCALATING, now - timedelta(days=1)),
        ("K-WIN-2", FeedIssueStatus.FOR_REVIEW, now - timedelta(days=2)),
        ("K-WIN-3", FeedIssueStatus.FOR_REVIEW, now - timedelta(days=3)),
        ("K-WIN-4", FeedIssueStatus.RESOLVED, now - timedelta(days=5)),
        ("K-OLD-1", FeedIssueStatus.FOR_REVIEW, now - timedelta(days=30)),
        ("K-OLD-2", FeedIssueStatus.ACKNOWLEDGED, now - timedelta(days=30)),
    ]
    for cluster_id, status, last_seen in seeds:
        TraceErrorGroup.objects.create(
            project=project,
            cluster_id=cluster_id,
            error_type="window-error",
            source=ClusterSource.SCANNER,
            issue_group="Tool Failures",
            title=cluster_id,
            status=status,
            first_seen=last_seen,
            last_seen=last_seen,
        )
    pids = [str(project.id)]
    days = 7

    stats = feed.get_stats(pids, time_range_days=days)
    listed = feed.list_clusters(pids, time_range_days=days, limit=100)

    assert stats.total_errors == listed.total == 4
    assert {row.cluster_id for row in listed.data} == {
        "K-WIN-1",
        "K-WIN-2",
        "K-WIN-3",
        "K-WIN-4",
    }
    for status in FeedIssueStatus:
        by_status = feed.list_clusters(pids, status=status, time_range_days=days)
        assert getattr(stats, status.value) == by_status.total, status
    assert stats.acknowledged == 0
    assert feed.get_stats(pids).total_errors == 6
