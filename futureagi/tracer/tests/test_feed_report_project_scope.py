"""An issue's pattern summary reads only its own project's investigation reports.

Trace ids are chosen by the client, so another project, or another
organization, can hold a current investigation report for a trace id that is
also a member of this issue. The overview's "Missing step" card and its key
moments read reports by trace id alone, so the other report's tools and key
moments shaped this issue's pattern summary, on the issue page and on public
issue share links alike. They now read the issue's project only.

Reports carry a workspace, so a request's workspace context already hid
another organization's report; it did not hide another project's report in
the same organization, and a caller with no workspace context saw every
report. Both cases are covered here.

ClickHouse-backed reads are stubbed; the reports live in Postgres.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.project import Project
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.models.trace_investigation import (
    TraceInvestigationGroupingStatus,
    TraceInvestigationKeyMoment,
    TraceInvestigationReport,
    TraceInvestigationSource,
    TraceInvestigationTool,
)
from tracer.queries import feed

pytestmark = pytest.mark.django_db

TRACE_A = str(uuid.uuid4())
TRACE_B = str(uuid.uuid4())
CLUSTER_ID = "E-REPORT-SCOPE-1"
LOCAL_TOOL = "check_refund_policy"
OTHER_TOOL = "start_wire_transfer"
LOCAL_MOMENT = "Agent promised a refund without checking the policy"
OTHER_MOMENT = "Moment from a report in another project"


def _members_without_ch(trace_ids, *_args, **_kwargs):
    return {str(t): feed._CHTraceShim(str(t), None) for t in trace_ids}


class _NoClickHouse:
    """``get_reader()`` stand-in: every ClickHouse read finds nothing."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


@pytest.fixture
def no_clickhouse():
    """Stub ClickHouse and vector reads; the pattern summary's report-based
    builders run for real."""
    with (
        patch.object(feed, "get_reader", lambda: _NoClickHouse()),
        patch.object(feed, "_resolve_member_traces", side_effect=_members_without_ch),
        patch.object(feed, "_get_root_spans_batch", return_value={}),
        patch.object(feed, "_get_trace_totals_batch", return_value={}),
        patch.object(feed, "_get_trace_costs_batch", return_value={}),
        patch.object(feed, "_get_investigation_reports_batch", return_value={}),
        patch.object(feed, "_ch_trace_preview", return_value=None),
        patch.object(feed, "_user_and_session_counts", return_value=({}, {})),
        patch.object(feed, "is_voice_project", return_value=False),
        patch.object(feed, "_passing_baseline_trace_ids", return_value=[]),
        patch.object(feed, "_insight_distinctive_topic", return_value=None),
        patch.object(feed, "_fetch_success_trace_pass_reel", return_value=[]),
        patch.object(feed, "_cluster_highlight_terms", return_value=[]),
        patch.object(feed, "_fetch_events_over_time_with_passing", return_value=[]),
        patch.object(feed, "_users_by_day", return_value=({}, 0)),
        patch.object(feed, "_users_affected_in_window", return_value=0),
        patch.object(feed, "_project_scope_total", return_value=10),
        # The recording gate's probe of the issue's traces: no span of them
        # has a resource mark.
        patch(
            "tracer.services.simulation_recordings.evidence_execute",
            return_value=[],
        ),
    ):
        yield


@pytest.fixture
def error_feed_licensed():
    with patch("tfc.ee_gating.check_ee_feature", return_value=None) as gate:
        yield gate


def _project(organization, workspace, name):
    return Project.objects.create(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _report(project, trace_id, missing_tool, moment):
    """A current scan report on ``trace_id`` in ``project``: ``missing_tool``
    was available and never called, and one key moment."""
    report = TraceInvestigationReport.objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        source=TraceInvestigationSource.LEGACY_SCAN,
        source_record_id=uuid.uuid4(),
        trace_id=trace_id,
        recorded_at=timezone.now(),
        is_current=True,
        has_issues=True,
        execution_status="completed",
        grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
    )
    TraceInvestigationTool.objects.create(
        report=report, ordinal=0, role="available", name=missing_tool
    )
    TraceInvestigationKeyMoment.objects.create(
        report=report, ordinal=0, kevinified=moment, verbatim=moment
    )
    return report


@pytest.fixture
def scope(organization, workspace, user):
    """A scanner issue with two member trace ids. Another project in the same
    organization and a project in another organization use the same ids."""
    local_project = _project(organization, workspace, "Local Feed Project")
    sibling_project = _project(organization, workspace, "Sibling Project")
    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:8]}")
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Org Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    other_org_project = _project(other_org, other_workspace, "Other Org Project")
    now = timezone.now()
    cluster = TraceErrorGroup.objects.create(
        project=local_project,
        cluster_id=CLUSTER_ID,
        target_type="error_feed",
        source=ClusterSource.SCANNER,
        error_type="tool_failure",
        issue_group="Tool Failures",
        title="Refund tool call failed",
        first_seen=now - timedelta(days=1),
        last_seen=now,
    )
    for trace_id in (TRACE_A, TRACE_B):
        ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    return {
        "cluster": cluster,
        "workspace": workspace,
        "organization": organization,
        "user": user,
        "local": local_project,
        "sibling": sibling_project,
        "other_org": other_org_project,
    }


def _reports_in(project, tool, moment):
    for trace_id in (TRACE_A, TRACE_B):
        _report(project, trace_id, tool, moment)


def _summary(scope):
    return feed._fetch_pattern_summary(CLUSTER_ID, str(scope["cluster"].project_id))


def _missing_step(insights):
    """The "Missing step" card's evidence, or None. Works on dataclasses and
    serialized dicts."""
    for insight in insights:
        if not isinstance(insight, dict):
            insight = {"title": insight.title, "evidence": insight.evidence}
        if insight["title"] == "Missing step":
            return insight["evidence"]
    return None


def _moments(key_moments):
    return [
        m["kevinified"] if isinstance(m, dict) else m.kevinified for m in key_moments
    ]


LOCAL_EVIDENCE = {"tool": LOCAL_TOOL, "missing_in": 2, "traces_with_tools": 2}


def _share_issue(auth_client):
    response = auth_client.post(
        "/tracer/shared-links/",
        data={
            "resource_type": "error_feed_issue",
            "resource_id": CLUSTER_ID,
            "access_type": "public",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.json()
    return response.json()["result"]["token"]


# ---------------------------------------------------------------------------
# Pattern summary read
# ---------------------------------------------------------------------------


def test_pattern_summary_reads_only_the_issues_own_reports(scope, no_clickhouse):
    """Positive control: the issue's own reports still drive the card."""
    _reports_in(scope["local"], LOCAL_TOOL, LOCAL_MOMENT)
    _reports_in(scope["sibling"], OTHER_TOOL, OTHER_MOMENT)
    _reports_in(scope["other_org"], OTHER_TOOL, OTHER_MOMENT)

    summary = _summary(scope)

    assert _missing_step(summary.insights) == LOCAL_EVIDENCE
    assert _moments(summary.key_moments) == [LOCAL_MOMENT]


def test_pattern_summary_ignores_another_projects_reports(scope, no_clickhouse):
    _reports_in(scope["sibling"], OTHER_TOOL, OTHER_MOMENT)

    summary = _summary(scope)

    assert _missing_step(summary.insights) is None
    assert _moments(summary.key_moments) == []


def test_pattern_summary_ignores_another_organizations_reports_without_a_workspace(
    scope, no_clickhouse
):
    """A caller with no workspace context (a background job, say) must not see
    another organization's report either."""
    _reports_in(scope["other_org"], OTHER_TOOL, OTHER_MOMENT)

    clear_workspace_context()
    try:
        summary = _summary(scope)
    finally:
        set_workspace_context(
            workspace=scope["workspace"],
            organization=scope["organization"],
            user=scope["user"],
        )

    assert _missing_step(summary.insights) is None
    assert _moments(summary.key_moments) == []


def test_report_reads_without_a_project_return_nothing(scope):
    _reports_in(scope["local"], LOCAL_TOOL, LOCAL_MOMENT)

    assert feed._insight_missing_tool([TRACE_A, TRACE_B], project_id=None) is None
    assert feed._scanner_key_moments([TRACE_A, TRACE_B], project_id=None) == []


def test_co_occurring_issue_titles_come_from_the_issues_project(scope):
    """A co-occurring issue is named from this project's cluster, not from
    another organization's cluster that happens to share its cluster id."""
    sibling_issue = TraceErrorGroup.objects.create(
        project=scope["local"],
        cluster_id="E-REPORT-SCOPE-2",
        target_type="error_feed",
        source=ClusterSource.SCANNER,
        error_type="tool_failure",
        title="Local co-occurring issue",
    )
    ErrorClusterTraces.objects.create(cluster=sibling_issue, trace_id=TRACE_A)
    TraceErrorGroup.objects.create(
        project=scope["other_org"],
        cluster_id="E-REPORT-SCOPE-2",
        target_type="error_feed",
        source=ClusterSource.SCANNER,
        error_type="tool_failure",
        title="Another organization's issue",
    )

    issues = feed._fetch_co_occurring_issues(CLUSTER_ID, str(scope["local"].id))

    assert [(i.id, i.title) for i in issues] == [
        ("E-REPORT-SCOPE-2", "Local co-occurring issue")
    ]


# ---------------------------------------------------------------------------
# Signed-in issue page
# ---------------------------------------------------------------------------


def test_issue_overview_pattern_summary_uses_only_local_reports(
    auth_client, scope, no_clickhouse, error_feed_licensed
):
    _reports_in(scope["local"], LOCAL_TOOL, LOCAL_MOMENT)
    _reports_in(scope["sibling"], OTHER_TOOL, OTHER_MOMENT)
    _reports_in(scope["other_org"], OTHER_TOOL, OTHER_MOMENT)

    response = auth_client.get(f"/tracer/feed/issues/{CLUSTER_ID}/overview/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    pattern = response.json()["result"]["pattern_summary"]
    assert _missing_step(pattern["insights"]) == LOCAL_EVIDENCE
    assert _moments(pattern["key_moments"]) == [LOCAL_MOMENT]


def test_issue_overview_pattern_summary_ignores_another_organizations_reports(
    auth_client, scope, no_clickhouse, error_feed_licensed
):
    _reports_in(scope["other_org"], OTHER_TOOL, OTHER_MOMENT)

    response = auth_client.get(f"/tracer/feed/issues/{CLUSTER_ID}/overview/")

    assert response.status_code == status.HTTP_200_OK, response.json()
    pattern = response.json()["result"]["pattern_summary"]
    assert _missing_step(pattern["insights"]) is None
    assert _moments(pattern["key_moments"]) == []


# ---------------------------------------------------------------------------
# Public issue share link (no sign-in)
# ---------------------------------------------------------------------------


def test_public_issue_link_pattern_summary_uses_only_local_reports(
    api_client, auth_client, scope, no_clickhouse, error_feed_licensed
):
    _reports_in(scope["local"], LOCAL_TOOL, LOCAL_MOMENT)
    _reports_in(scope["sibling"], OTHER_TOOL, OTHER_MOMENT)
    _reports_in(scope["other_org"], OTHER_TOOL, OTHER_MOMENT)
    token = _share_issue(auth_client)

    resolved = api_client.get(f"/tracer/shared/{token}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    pattern = resolved.json()["data"]["overview"]["pattern_summary"]
    assert _missing_step(pattern["insights"]) == LOCAL_EVIDENCE
    assert _moments(pattern["key_moments"]) == [LOCAL_MOMENT]


def test_public_issue_link_pattern_summary_ignores_another_organizations_reports(
    api_client, auth_client, scope, no_clickhouse, error_feed_licensed
):
    _reports_in(scope["other_org"], OTHER_TOOL, OTHER_MOMENT)
    token = _share_issue(auth_client)

    resolved = api_client.get(f"/tracer/shared/{token}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.json()
    pattern = resolved.json()["data"]["overview"]["pattern_summary"]
    assert _missing_step(pattern["insights"]) is None
    assert _moments(pattern["key_moments"]) == []
