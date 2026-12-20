from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from accounts.models.organization import Organization
from tracer.models.project import Project
from tracer.models.trace_error_analysis import ErrorClusterTraces, TraceErrorGroup
from tracer.queries.feed import get_cluster_detail, list_clusters


def _make_org_and_projects():
    org = Organization.objects.create(name="LST Hardening Org")
    p1 = Project.no_workspace_objects.create(
        name="LST Project A",
        organization=org,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    p2 = Project.no_workspace_objects.create(
        name="LST Project B",
        organization=org,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    return org, p1, p2


@pytest.mark.django_db
def test_list_clusters_breaks_last_seen_ties_deterministically_by_id():
    _, p1, _ = _make_org_and_projects()
    tied_ts = timezone.now() - timedelta(hours=2)

    created = [
        TraceErrorGroup.no_workspace_objects.create(
            project=p1,
            cluster_id=f"S-TIE{i:02d}",
            issue_group=f"grp-tie-{i:02d}",
            source="scanner",
            title=f"Tied issue {i}",
            error_type="ToolError",
            status="for_review",
            priority="medium",
            target_type="error_feed",
            last_seen=tied_ts,
            first_seen=tied_ts,
        )
        for i in range(4)
    ]
    expected_ids = [c.cluster_id for c in sorted(created, key=lambda c: c.id)]

    with (
        patch("tracer.queries.feed._fetch_trends_batch", return_value={}),
        patch("tracer.queries.feed._user_and_session_counts", return_value=({}, {})),
        patch("tracer.queries.feed._fetch_latest_trace_id_batch", return_value={}),
        patch("tracer.queries.feed.voice_project_ids", return_value=set()),
    ):
        page1 = list_clusters([str(p1.id)], sort_by="last_seen", limit=2, offset=0)
        page2 = list_clusters([str(p1.id)], sort_by="last_seen", limit=2, offset=2)

    got_ids = [r.cluster_id for r in page1.data] + [r.cluster_id for r in page2.data]
    assert got_ids == expected_ids


@pytest.mark.django_db
def test_get_cluster_detail_scopes_to_requested_project():
    _, p1, p2 = _make_org_and_projects()
    now = timezone.now()
    TraceErrorGroup.no_workspace_objects.create(
        project=p1,
        cluster_id="S-SHARED01",
        issue_group="grp-shared-a",
        source="scanner",
        title="Project A issue",
        error_type="ToolError",
        status="for_review",
        priority="medium",
        target_type="error_feed",
        last_seen=now,
        first_seen=now,
    )
    TraceErrorGroup.no_workspace_objects.create(
        project=p2,
        cluster_id="S-SHARED01",
        issue_group="grp-shared-b",
        source="scanner",
        title="Project B issue",
        error_type="ToolError",
        status="for_review",
        priority="medium",
        target_type="error_feed",
        last_seen=now,
        first_seen=now,
    )

    with (
        patch("tracer.queries.feed._fetch_trends_batch", return_value={}),
        patch("tracer.queries.feed._user_and_session_counts", return_value=({}, {})),
        patch("tracer.queries.feed._fetch_latest_trace_id_batch", return_value={}),
        patch("tracer.queries.feed.is_voice_project", return_value=False),
    ):
        detail_b = get_cluster_detail("S-SHARED01", project_ids=[str(p2.id)])

    assert detail_b is not None
    assert detail_b.row.project_id == str(p2.id)
    assert detail_b.row.error.name == "Project B issue"


@pytest.mark.django_db
def test_backfill_error_feed_last_seen_dry_run_and_apply():
    _, p1, _ = _make_org_and_projects()
    investigation_ts = timezone.now()
    call_ts = investigation_ts - timedelta(days=12)

    cluster = TraceErrorGroup.no_workspace_objects.create(
        project=p1,
        cluster_id="S-BACKFILL01",
        source="scanner",
        title="Historical call issue",
        error_type="ToolError",
        status="for_review",
        priority="medium",
        target_type="error_feed",
        last_seen=investigation_ts,
        first_seen=investigation_ts,
    )
    ErrorClusterTraces.no_workspace_objects.create(
        cluster=cluster,
        occurred_at=call_ts,
    )

    out = StringIO()
    call_command(
        "backfill_error_feed_last_seen",
        project_id=str(p1.id),
        stdout=out,
    )
    assert "[DRY-RUN]" in out.getvalue()
    assert "updated=1" in out.getvalue()
    cluster.refresh_from_db()
    assert cluster.last_seen == investigation_ts

    out_apply = StringIO()
    call_command(
        "backfill_error_feed_last_seen",
        project_id=str(p1.id),
        apply=True,
        stdout=out_apply,
    )
    assert "[APPLIED]" in out_apply.getvalue()
    cluster.refresh_from_db()
    assert cluster.last_seen == call_ts
