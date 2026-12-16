"""Tests for Error Feed issue status transition validation and same-status no-op."""

from __future__ import annotations

import pytest

from tracer.models.feed_alert import (
    ErrorFeedAlertRule,
    ErrorFeedIssueEvent,
    FeedAlertTrigger,
)
from tracer.models.trace_error_analysis import (
    ClusterSource,
    FeedIssueStatus,
    TraceErrorGroup,
)

pytestmark = pytest.mark.django_db

LIST_URL = "/tracer/feed/issues/"


@pytest.fixture
def entitled(monkeypatch):
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)


@pytest.mark.parametrize(
    "initial_status",
    [
        FeedIssueStatus.FOR_REVIEW,
        FeedIssueStatus.ACKNOWLEDGED,
        FeedIssueStatus.ESCALATING,
    ],
)
def test_patch_reopened_from_non_resolved_returns_400_and_writes_nothing(
    auth_client, observe_project, entitled, initial_status
):
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id=f"ERR-{initial_status.upper()}",
        error_type="ValueError",
        issue_group="Runtime",
        source=ClusterSource.SCANNER,
        status=initial_status,
        status_origin="auto",
        status_revision=3,
    )

    res = auth_client.patch(
        f"{LIST_URL}{cluster.cluster_id}/",
        {"project_id": str(observe_project.id), "status": FeedIssueStatus.REOPENED},
        format="json",
    )
    assert res.status_code == 400, res.data

    cluster.refresh_from_db()
    assert cluster.status == initial_status
    assert cluster.status_origin == "auto"
    assert cluster.status_revision == 3


def test_patch_reopened_from_resolved_succeeds(auth_client, observe_project, entitled):
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="ERR-RES-REOPEN",
        error_type="ValueError",
        issue_group="Runtime",
        source=ClusterSource.SCANNER,
        status=FeedIssueStatus.RESOLVED,
        status_origin="manual",
        status_revision=2,
    )

    res = auth_client.patch(
        f"{LIST_URL}{cluster.cluster_id}/",
        {"project_id": str(observe_project.id), "status": FeedIssueStatus.REOPENED},
        format="json",
    )
    assert res.status_code == 200, res.data
    assert res.data["result"]["row"]["status"] == FeedIssueStatus.REOPENED

    cluster.refresh_from_db()
    assert cluster.status == FeedIssueStatus.REOPENED
    assert cluster.status_revision == 3


@pytest.mark.parametrize(
    "status",
    [
        FeedIssueStatus.FOR_REVIEW,
        FeedIssueStatus.ACKNOWLEDGED,
        FeedIssueStatus.ESCALATING,
        FeedIssueStatus.RESOLVED,
        FeedIssueStatus.REOPENED,
    ],
)
def test_patch_same_status_is_noop_for_revisions_and_events(
    auth_client, observe_project, entitled, status
):
    ErrorFeedAlertRule.objects.create(
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        project=observe_project,
        name="Status rule",
        trigger_type=FeedAlertTrigger.ESCALATING,
        slack_channel_id="C123",
        enabled=True,
    )
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id=f"NOOP-{status.upper()[:10]}",
        error_type="ValueError",
        issue_group="Runtime",
        source=ClusterSource.SCANNER,
        status=status,
        status_origin="manual",
        status_revision=5,
        status_changed_at=None,
    )
    events_before = ErrorFeedIssueEvent.no_workspace_objects.filter(
        cluster=cluster
    ).count()

    res = auth_client.patch(
        f"{LIST_URL}{cluster.cluster_id}/",
        {"project_id": str(observe_project.id), "status": status},
        format="json",
    )
    assert res.status_code == 200, res.data
    assert res.data["result"]["row"]["status"] == status

    cluster.refresh_from_db()
    assert cluster.status == status
    assert cluster.status_origin == "manual"
    assert cluster.status_revision == 5
    assert cluster.status_changed_at is None
    assert (
        ErrorFeedIssueEvent.no_workspace_objects.filter(cluster=cluster).count()
        == events_before
    )
