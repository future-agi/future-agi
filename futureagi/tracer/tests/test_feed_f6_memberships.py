"""F6 Feed reads use current findings, not raw junction row cardinality."""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    FeedIssueStatus,
    Priority,
    TraceErrorGroup,
)
from tracer.models.trace_grouping import TraceGroupingIssueState, TraceGroupingScope
from tracer.models.trace_investigation import (
    TraceInvestigationEvidenceReceipt,
    TraceInvestigationFinding,
    TraceInvestigationFindingEvidence,
    TraceInvestigationGroupingStatus,
)
from tracer.queries import feed, scan_clustering
from tracer.services.grouping.publish import _recount
from tracer.services.simulation_recordings import strict_mode_value
from tracer.tests.test_grouping_snapshot import _saved_report
from tracer.types.feed_types import FeedUpdatePayload
from tracer.views.feed.linear_issue_view import CreateLinearIssueView

pytestmark = pytest.mark.django_db


@pytest.fixture
def omega_issue(observe_project):
    report = _saved_report(observe_project)
    report.grouping_status = TraceInvestigationGroupingStatus.COMPLETED
    report.save(update_fields=["grouping_status", "updated_at"])
    scope = TraceGroupingScope.objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
    )
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="F6-FEED-1",
        error_type="investigation_finding",
        issue_group="Investigation findings",
        title="Incorrect refund amount",
        error_count=1,
        total_events=1,
        unique_traces=1,
    )
    state = TraceGroupingIssueState.objects.create(scope=scope, cluster=cluster)
    finding = report.findings.get(finding_id="finding-1")
    finding.cluster = cluster
    finding.save(update_fields=["cluster", "updated_at"])
    ErrorClusterTraces.objects.create(
        cluster=cluster, trace_id=report.trace_id, finding=finding
    )
    return report, cluster, state, finding


def test_recount_keeps_existing_investigation(omega_issue):
    _, cluster, state, _ = omega_issue
    cluster.rca_synthesis = "Confirmed cause"
    cluster.rca_fix = "Confirmed fix"
    cluster.save(update_fields=["rca_synthesis", "rca_fix", "updated_at"])

    _recount(state)

    cluster.refresh_from_db()
    assert cluster.rca_synthesis == "Confirmed cause"
    assert cluster.rca_fix == "Confirmed fix"


def test_f6_membership_requires_current_completed_matching_finding(omega_issue):
    report, cluster, state, finding = omega_issue
    members = feed._current_memberships().filter(cluster=cluster)
    assert members.count() == 1

    report.grouping_status = TraceInvestigationGroupingStatus.PENDING
    report.save(update_fields=["grouping_status", "updated_at"])
    assert members.count() == 0
    report.grouping_status = TraceInvestigationGroupingStatus.COMPLETED
    report.save(update_fields=["grouping_status", "updated_at"])

    finding.cluster = None
    finding.save(update_fields=["cluster", "updated_at"])
    assert members.count() == 0
    finding.cluster = cluster
    finding.save(update_fields=["cluster", "updated_at"])

    member = ErrorClusterTraces.objects.get(finding=finding)
    member.trace_id = uuid.uuid4()
    member.save(update_fields=["trace", "updated_at"])
    assert members.count() == 0
    member.trace_id = report.trace_id
    member.save(update_fields=["trace", "updated_at"])

    state.dirty = True
    state.save(update_fields=["dirty", "updated_at"])
    assert members.count() == 0
    assert not feed._base_qs([str(cluster.project_id)]).filter(pk=cluster.pk).exists()
    assert not feed._cluster_qs_for_access(
        cluster.cluster_id, [str(cluster.project_id)]
    ).exists()
    state.dirty = False
    state.save(update_fields=["dirty", "updated_at"])
    assert members.count() == 1

    report.is_current = False
    report.save(update_fields=["is_current", "updated_at"])
    assert members.count() == 0


def test_unmarked_legacy_and_eval_memberships_keep_their_units(omega_issue):
    _report, omega_cluster, _state, _finding = omega_issue
    legacy = TraceErrorGroup.objects.create(
        project=omega_cluster.project,
        cluster_id="LEGACY-FEED-1",
        error_type="legacy",
        issue_group="Tool Failures",
        source=ClusterSource.SCANNER,
    )
    eval_group = TraceErrorGroup.objects.create(
        project=omega_cluster.project,
        cluster_id="EVAL-FEED-1",
        error_type="eval",
        issue_group="Test eval",
        source=ClusterSource.EVAL,
    )
    legacy_member = ErrorClusterTraces.objects.create(
        cluster=legacy, trace_id=uuid.uuid4()
    )
    eval_member = ErrorClusterTraces.objects.create(
        cluster=eval_group, trace_session_id=uuid.uuid4()
    )

    assert feed._current_memberships().filter(pk=legacy_member.pk).exists()
    assert feed._current_memberships().filter(pk=eval_member.pk).exists()
    legacy_member.deleted = True
    legacy_member.save(update_fields=["deleted", "updated_at"])
    assert not feed._current_memberships().filter(pk=legacy_member.pk).exists()


def test_f6_pages_distinct_traces_before_offset_and_keeps_missing_ch(omega_issue):
    report, cluster, _state, _first = omega_issue
    for ordinal in range(1, 101):
        finding = TraceInvestigationFinding.objects.create(
            id=uuid.uuid4(),
            report=report,
            finding_id=f"extra-{ordinal}",
            ordinal=ordinal,
            statement=f"Finding {ordinal}",
            cluster=cluster,
        )
        ErrorClusterTraces.objects.create(
            cluster=cluster, trace_id=report.trace_id, finding=finding
        )

    project_id = str(cluster.project_id)
    with (
        patch.object(feed, "_get_root_spans_batch", return_value={}),
        patch.object(feed, "_get_trace_totals_batch", return_value={}),
        patch.object(feed, "_get_trace_costs_batch", return_value={}),
        patch.object(feed, "_get_trace_scores_batch", return_value={}),
        patch.object(feed, "_get_investigation_reports_batch", return_value={}),
        patch.object(feed, "_session_judges_batch", return_value={}),
    ):
        first_page, total, _ = feed._fetch_trace_rows(
            cluster.cluster_id, project_id, limit=1, offset=0
        )
        second_page, second_total, _ = feed._fetch_trace_rows(
            cluster.cluster_id, project_id, limit=1, offset=1
        )

    assert total == second_total == 1
    assert [row.id for row in first_page] == [str(report.trace_id)]
    assert first_page[0].input is None  # CH content unavailable, member still visible
    assert second_page == []

    member = feed._members_with_occurrence_time().filter(cluster=cluster).first()
    assert member.occurrence_at == report.recorded_at
    # The report's date is fixed, so the 14-day window must not follow the wall clock.
    now = report.recorded_at + timedelta(days=1)
    with (
        patch.object(feed.timezone, "now", return_value=now),
        patch.object(feed, "_avg_eval_score", return_value=None),
        patch.object(feed, "_users_affected_in_window", return_value=0),
        patch.object(
            feed.timezone, "now", return_value=report.recorded_at + timedelta(hours=1)
        ),
    ):
        metrics = feed._fetch_trend_metrics(cluster.cluster_id, project_id, days=14)
    assert metrics[0].value == "100%"  # 101 findings, one distinct failing trace


def test_f6_reel_uses_only_evidence_linked_to_selected_issue(omega_issue):
    report, cluster, scope, finding = omega_issue
    other_cluster = TraceErrorGroup.objects.create(
        project=cluster.project,
        cluster_id="F6-FEED-2",
        error_type="investigation_finding",
        issue_group="Investigation findings",
    )
    TraceGroupingIssueState.objects.create(scope=scope.scope, cluster=other_cluster)
    other_finding = TraceInvestigationFinding.objects.create(
        id=uuid.uuid4(),
        report=report,
        finding_id="unrelated",
        ordinal=1,
        statement="Different mechanism",
        cluster=other_cluster,
    )
    other_receipt = TraceInvestigationEvidenceReceipt.objects.create(
        report=report,
        evidence_id="unrelated-receipt",
        ordinal=2,
        span_id="other-span",
        excerpt="Evidence for the different issue",
    )
    TraceInvestigationFindingEvidence.objects.create(
        finding=other_finding, evidence=other_receipt
    )
    ErrorClusterTraces.objects.create(
        cluster=other_cluster, trace_id=report.trace_id, finding=other_finding
    )

    selected = feed._cluster_findings_by_trace(
        cluster.cluster_id, str(cluster.project_id), [str(report.trace_id)]
    )
    selected_findings = selected[str(report.trace_id)]
    assert [item.id for item, _citations in selected_findings] == [finding.id]
    reel = feed._omega_findings_to_reel(selected_findings, [])

    assert [step["label"] for step in reel] == ["FINDING", "DECISIVE"]
    assert [step["raw"] for step in reel] == ["requested=100; executed=10"] * 2
    assert {step["evidence_id"] for step in reel} == {"evidence-1"}
    assert finding.id != other_finding.id


def test_brief_derived_cards_ignore_unattached_or_dirty_f6_findings(omega_issue):
    report, cluster, state, finding = omega_issue
    TraceInvestigationFinding.objects.create(
        id=uuid.uuid4(),
        report=report,
        finding_id="unattached",
        ordinal=1,
        statement="Stale unrelated issue text",
        cluster=cluster,
    )

    cluster_ids, docs = feed._project_cluster_briefs_corpus(str(cluster.project_id))
    assert cluster_ids == [cluster.cluster_id]
    assert docs == [finding.statement]

    state.dirty = True
    state.save(update_fields=["dirty", "updated_at"])
    assert feed._project_cluster_briefs_corpus(str(cluster.project_id)) == ([], [])


def test_feed_human_edits_fence_f6_but_leave_legacy_updates_alone(omega_issue, user):
    _report, cluster, state, _finding = omega_issue
    scope = state.scope
    old_revision = state.revision
    old_registry = scope.registry_revision
    payload = FeedUpdatePayload(
        status=FeedIssueStatus.ACKNOWLEDGED,
        severity="high",
        assignee=user.email,
        assignee_provided=True,
    )
    with patch.object(feed, "get_cluster_detail", return_value="detail"):
        assert (
            feed.update_cluster(cluster.cluster_id, [str(cluster.project_id)], payload)
            == "detail"
        )
    cluster.refresh_from_db()
    state.refresh_from_db()
    scope.refresh_from_db()
    assert (cluster.status, cluster.priority, cluster.assignee_id) == (
        FeedIssueStatus.ACKNOWLEDGED,
        Priority.HIGH,
        user.id,
    )
    assert state.protected is True
    assert state.revision == old_revision + 1
    assert scope.registry_revision == old_registry + 1

    with patch.object(feed, "get_cluster_detail", return_value="detail"):
        feed.update_cluster(
            cluster.cluster_id,
            [str(cluster.project_id)],
            FeedUpdatePayload(assignee=None, assignee_provided=True),
        )
    cluster.refresh_from_db()
    state.refresh_from_db()
    scope.refresh_from_db()
    assert cluster.assignee_id is None
    assert state.revision == old_revision + 2
    assert scope.registry_revision == old_registry + 2

    legacy = TraceErrorGroup.objects.create(
        project=cluster.project,
        cluster_id="LEGACY-HUMAN-EDIT",
        error_type="legacy",
        issue_group="Tool Failures",
        source=ClusterSource.SCANNER,
    )
    with patch.object(feed, "get_cluster_detail", return_value="detail"):
        feed.update_cluster(
            legacy.cluster_id,
            [str(cluster.project_id)],
            FeedUpdatePayload(status=FeedIssueStatus.RESOLVED),
        )
    legacy.refresh_from_db()
    scope.refresh_from_db()
    assert legacy.status == FeedIssueStatus.RESOLVED
    assert scope.registry_revision == old_registry + 2

    state.dirty = True
    state.save(update_fields=["dirty", "updated_at"])
    with patch.object(feed, "get_cluster_detail") as detail:
        assert (
            feed.update_cluster(
                cluster.cluster_id,
                [str(cluster.project_id)],
                FeedUpdatePayload(status=FeedIssueStatus.RESOLVED),
            )
            is None
        )
    detail.assert_not_called()
    cluster.refresh_from_db()
    scope.refresh_from_db()
    assert cluster.status == FeedIssueStatus.ACKNOWLEDGED
    assert scope.registry_revision == old_registry + 2


def test_repeated_severity_edit_does_not_churn_f6_versions(omega_issue, user):
    _report, cluster, state, _finding = omega_issue
    scope = state.scope
    payload = FeedUpdatePayload(
        status=FeedIssueStatus.ACKNOWLEDGED,
        severity="high",
        assignee=user.email,
        assignee_provided=True,
    )
    with patch.object(feed, "get_cluster_detail", return_value="detail"):
        feed.update_cluster(cluster.cluster_id, [str(cluster.project_id)], payload)
        state.refresh_from_db()
        scope.refresh_from_db()
        first_revision = state.revision
        first_registry_revision = scope.registry_revision

        severity_only = FeedUpdatePayload(
            severity="high", assignee=user.email, assignee_provided=True
        )
        feed.update_cluster(
            cluster.cluster_id, [str(cluster.project_id)], severity_only
        )

    cluster.refresh_from_db()
    state.refresh_from_db()
    scope.refresh_from_db()
    assert cluster.priority == Priority.HIGH
    assert state.protected is True
    assert state.revision == first_revision
    assert scope.registry_revision == first_registry_revision


def test_linear_link_protects_f6_before_mocked_external_call(
    omega_issue, user, monkeypatch
):
    _report, cluster, state, _finding = omega_issue
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)
    scope = state.scope
    issue = {
        "url": "https://linear.app/example/issue/TEAM-123",
        "identifier": "TEAM-123",
        "title": "Investigate refund mismatch",
    }
    with (
        patch(
            "integrations.models.integration_connection.IntegrationConnection.objects.filter"
        ) as connections,
        patch(
            "tracer.views.feed.linear_issue_view.CredentialManager.decrypt",
            return_value={"token": "mock"},
        ),
        patch(
            "integrations.services.linear_service.LinearService.create_issue",
            return_value=issue,
        ) as create_issue,
    ):
        connections.return_value.exclude.return_value.order_by.return_value.first.return_value = SimpleNamespace(
            encrypted_credentials="mock"
        )
        request = APIRequestFactory().post(
            f"/tracer/feed/issues/{cluster.cluster_id}/create-linear-issue/",
            {"team_id": "team-local-test"},
            format="json",
        )
        force_authenticate(request, user=user)
        # force_authenticate skips the authentication class that resolves
        # the request's organization; the view reads only that organization.
        request.organization = cluster.project.organization
        request.workspace = cluster.project.workspace
        response = CreateLinearIssueView.as_view()(
            request, cluster_id=cluster.cluster_id
        )

    assert response.status_code == 200
    create_issue.assert_called_once()
    cluster.refresh_from_db()
    state.refresh_from_db()
    scope.refresh_from_db()
    assert (cluster.external_issue_url, cluster.external_issue_id) == (
        issue["url"],
        issue["identifier"],
    )
    assert state.protected is True
    assert state.revision == 3  # intent fence and durable link
    assert scope.registry_revision == 2


def test_legacy_scanner_writers_cannot_retitle_or_join_f6_issue(omega_issue):
    _report, cluster, _state, _finding = omega_issue
    with (
        patch.object(scan_clustering, "embed_texts") as embed,
        patch.object(scan_clustering, "_seed_severity") as severity,
    ):
        scan_clustering._retitle_from_members(cluster)
        scan_clustering._refresh_severity(cluster)
    embed.assert_not_called()
    severity.assert_not_called()
    with pytest.raises(ValueError, match="Omega-owned"):
        scan_clustering.assign_to_cluster(
            cluster.cluster_id, str(cluster.project_id), None, []
        )
    legacy = TraceErrorGroup.objects.create(
        project=cluster.project,
        cluster_id="S-LEGACY",
        error_type="legacy",
        issue_group="Tool Failures",
        source=ClusterSource.SCANNER,
    )
    assert (
        scan_clustering._merge_pg(
            cluster.cluster_id, legacy.cluster_id, str(cluster.project_id)
        )
        is None
    )
    cluster.refresh_from_db()
    assert cluster.deleted is False


def test_protected_empty_f6_issue_remains_readable_with_zero_members(omega_issue):
    _report, cluster, state, finding = omega_issue
    state.protected = True
    state.save(update_fields=["protected", "updated_at"])
    member = ErrorClusterTraces.objects.get(finding=finding)
    member.deleted = True
    member.save(update_fields=["deleted", "updated_at"])
    finding.cluster = None
    finding.save(update_fields=["cluster", "updated_at"])
    cluster.error_count = cluster.total_events = cluster.unique_traces = 0
    cluster.save(
        update_fields=["error_count", "total_events", "unique_traces", "updated_at"]
    )

    project_id = str(cluster.project_id)
    assert feed._base_qs([project_id]).filter(pk=cluster.pk).exists()
    assert feed._cluster_qs_for_access(cluster.cluster_id, [project_id]).exists()
    assert feed._fetch_trace_rows(cluster.cluster_id, project_id, 10, 0) == (
        [],
        0,
        True,
    )


def _members_without_ch(trace_ids, *_args, **_kwargs):
    return {str(t): feed._CHTraceShim(str(t), None) for t in trace_ids}


@pytest.fixture
def eval_no_clickhouse():
    with (
        patch.object(feed, "_resolve_member_traces", side_effect=_members_without_ch),
        patch.object(feed, "_get_root_spans_batch", return_value={}),
        patch.object(feed, "_get_trace_totals_batch", return_value={}),
        patch.object(feed, "_get_trace_costs_batch", return_value={}),
        patch.object(feed, "_get_trace_scores_batch", return_value={}),
        patch.object(feed, "_get_investigation_reports_batch", return_value={}),
        patch.object(feed, "_trace_judges_batch", return_value={}),
        patch.object(feed, "_session_judges_batch", return_value={}),
    ):
        yield


def _create_eval_member(cluster, *, created_at, trace_id=None, trace_session_id=None):
    row = ErrorClusterTraces.objects.create(
        cluster=cluster,
        trace_id=trace_id,
        trace_session_id=trace_session_id,
    )
    ErrorClusterTraces.objects.filter(pk=row.pk).update(created_at=created_at)
    return row


def test_eval_traces_tab_pages_distinct_traces(observe_project, eval_no_clickhouse):
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="EVAL-PAGE-1",
        error_type="eval",
        issue_group="Eval failure",
        source=ClusterSource.EVAL,
    )
    now = timezone.now()
    trace_a = uuid.uuid4()
    trace_b = uuid.uuid4()
    for minutes in (1, 2, 3):
        _create_eval_member(
            cluster, trace_id=trace_a, created_at=now - timedelta(minutes=minutes)
        )
    _create_eval_member(
        cluster, trace_id=trace_b, created_at=now - timedelta(minutes=10)
    )

    project_id = str(observe_project.id)
    page0, total0, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=1, offset=0
    )
    page1, total1, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=1, offset=1
    )
    page2, total2, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=1, offset=2
    )

    assert total0 == total1 == total2 == 2
    assert [row.id for row in page0] == [str(trace_a)]
    assert [row.id for row in page1] == [str(trace_b)]
    assert page2 == []


def test_eval_traces_tab_fills_the_page_when_traces_repeat(
    observe_project, eval_no_clickhouse
):
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="EVAL-PAGE-FILL",
        error_type="eval",
        issue_group="Eval failure",
        source=ClusterSource.EVAL,
    )
    now = timezone.now()
    for i in range(3):
        _create_eval_member(cluster, created_at=now - timedelta(seconds=i))

    trace_ids = [uuid.uuid4() for _ in range(5)]
    for idx, tid in enumerate(trace_ids):
        for rep in range(4):
            _create_eval_member(
                cluster,
                trace_id=tid,
                created_at=now - timedelta(minutes=10 + idx * 5 + rep),
            )

    project_id = str(observe_project.id)
    page, total, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=5, offset=0
    )
    assert total == 5
    assert [row.id for row in page] == [str(t) for t in trace_ids]


def test_eval_representative_traces_fill_limit_when_traces_repeat(
    observe_project, eval_no_clickhouse
):
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="EVAL-REP-FILL",
        error_type="eval",
        issue_group="Eval failure",
        source=ClusterSource.EVAL,
    )
    now = timezone.now()
    for i in range(3):
        _create_eval_member(cluster, created_at=now - timedelta(seconds=i))

    trace_ids = [uuid.uuid4() for _ in range(5)]
    for idx, tid in enumerate(trace_ids):
        for rep in range(4):
            _create_eval_member(
                cluster,
                trace_id=tid,
                created_at=now - timedelta(minutes=10 + idx * 5 + rep),
            )

    project_id = str(observe_project.id)
    cards = feed._fetch_representative_traces(
        cluster.cluster_id,
        project_id,
        limit=5,
        pass_reel=[],
        highlight_terms=[],
    )
    assert [card.id for card in cards] == [str(t) for t in trace_ids]


def test_eval_traces_tab_session_member_uses_its_latest_trace(
    observe_project, eval_no_clickhouse
):
    cluster = TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="EVAL-SESSION-PAGE",
        error_type="eval",
        issue_group="Eval failure",
        source=ClusterSource.EVAL,
    )
    now = timezone.now()
    session_id = uuid.uuid4()
    rep_trace_id = uuid.uuid4()
    older_trace_id = uuid.uuid4()
    _create_eval_member(
        cluster,
        trace_session_id=session_id,
        created_at=now - timedelta(minutes=1),
    )
    for minutes in (10, 11):
        _create_eval_member(
            cluster,
            trace_id=older_trace_id,
            created_at=now - timedelta(minutes=minutes),
        )

    project_id = str(observe_project.id)
    with patch.object(
        feed,
        "_session_rep_trace_map",
        return_value={str(session_id): str(rep_trace_id)},
    ):
        page0, total0, _ = feed._fetch_trace_rows(
            cluster.cluster_id, project_id, limit=1, offset=0
        )
        page1, total1, _ = feed._fetch_trace_rows(
            cluster.cluster_id, project_id, limit=1, offset=1
        )

    assert total0 == total1 == 2
    assert [row.id for row in page0] == [str(rep_trace_id)]
    assert [row.id for row in page1] == [str(older_trace_id)]


def _root(trace_id, *, attrs=None, input_text=None):
    """A lean root span of ``trace_id``: its string attributes and its
    ``input`` column."""
    return SimpleNamespace(
        trace_id=str(trace_id),
        attrs_string=attrs or {},
        input=input_text,
        start_time=None,
    )


class _SearchStore:
    """Root spans by trace id, behind the lean root read and the search
    prefilter, which finds any stored root text holding the needle (a
    superset, before any recording rule)."""

    def __init__(self):
        self.roots: dict[str, SimpleNamespace] = {}

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def root_trace_ids_matching(self, trace_ids, needle, *, project_id=None):
        needle = needle.lower()
        return [
            tid
            for tid in trace_ids
            if tid in self.roots
            and any(
                needle in str(text).lower()
                for text in (
                    *self.roots[tid].attrs_string.values(),
                    self.roots[tid].input,
                )
                if text
            )
        ]

    def root_ids_by_trace_ids(self, trace_ids, project_ids=None, **_kwargs):
        return {str(t): (f"root-{t}", None) for t in trace_ids if str(t) in self.roots}

    def roots_batch(self, trace_ids, project_id=None, **_kwargs):
        return {str(t): self.roots[str(t)] for t in trace_ids if str(t) in self.roots}


@pytest.fixture
def search_store():
    store = _SearchStore()
    with (
        patch.object(feed, "get_reader", return_value=store),
        patch.object(feed, "_get_root_spans_batch", side_effect=store.roots_batch),
        patch.object(feed, "_get_trace_totals_batch", return_value={}),
        patch.object(feed, "_get_trace_costs_batch", return_value={}),
        patch.object(feed, "_get_trace_scores_batch", return_value={}),
        patch.object(feed, "_get_investigation_reports_batch", return_value={}),
        patch.object(feed, "_session_judges_batch", return_value={}),
    ):
        yield store


def _eval_cluster(project, cluster_id):
    return TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_id,
        error_type="eval",
        issue_group="Eval failure",
        source=ClusterSource.EVAL,
    )


def test_eval_traces_tab_search_pages_the_matches(observe_project, search_store):
    cluster = _eval_cluster(observe_project, "EVAL-SEARCH-PAGE")
    now = timezone.now()
    trace_ids = [uuid.uuid4() for _ in range(5)]
    for idx, tid in enumerate(trace_ids):
        _create_eval_member(
            cluster, trace_id=tid, created_at=now - timedelta(minutes=idx)
        )
        text = "customer wants a refund" if idx % 2 == 0 else "billing change"
        search_store.roots[str(tid)] = _root(tid, attrs={"input.value": text})

    project_id = str(observe_project.id)
    first, total, first_exact = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=2, offset=0, search="REFUND"
    )
    second, second_total, second_exact = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=2, offset=2, search="REFUND"
    )
    assert first_exact and second_exact

    assert total == second_total == 3
    assert [row.id for row in first] == [str(trace_ids[0]), str(trace_ids[2])]
    assert [row.id for row in second] == [str(trace_ids[4])]


def test_eval_traces_tab_search_agrees_with_the_unsearched_list(
    observe_project, search_store
):
    """The searched rows are the unsearched rows whose id or strict-mode
    input holds the search, served alike; a word only inside a URL is not
    found."""
    cluster = _eval_cluster(observe_project, "EVAL-SEARCH-AGREE")
    now = timezone.now()
    roots = {
        "attribute": {"attrs": {"input.value": "Refund for order 7"}},
        "transcript": {
            "attrs": {
                "conversation.transcript.0.message.role": "user",
                "conversation.transcript.0.message.content": "I want my refund",
            }
        },
        "column": {"input_text": "refund request held in the input column"},
        "json": {
            "attrs": {"input.value": json.dumps({"question": "refund please\nnow"})}
        },
        "url_only": {"attrs": {"input.value": "see https://refund.example.test/a"}},
        "word_and_url": {
            "attrs": {"input.value": "refund via https://docs.example.test/b"}
        },
        "other": {"attrs": {"input.value": "billing change"}},
    }
    ids = {}
    for idx, (name, root) in enumerate(roots.items()):
        tid = uuid.uuid4()
        ids[name] = str(tid)
        _create_eval_member(
            cluster, trace_id=tid, created_at=now - timedelta(minutes=idx)
        )
        search_store.roots[str(tid)] = _root(tid, **root)

    project_id = str(observe_project.id)
    unsearched, _, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=50, offset=0
    )
    searched, total, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=50, offset=0, search="refund"
    )

    expected = [
        row
        for row in unsearched
        if "refund" in row.id.lower()
        or "refund" in str(strict_mode_value(row.input) or "").lower()
    ]
    assert [(row.id, row.input) for row in searched] == [
        (row.id, row.input) for row in expected
    ]
    assert total == len(expected)
    assert {row.id for row in searched} == {
        ids[name]
        for name in ("attribute", "transcript", "column", "json", "word_and_url")
    }


def test_eval_traces_tab_search_matches_a_trace_id_fragment(
    observe_project, search_store
):
    """An id fragment finds its trace whatever its input; a legacy member
    with no root span is never found, as its row is never built."""
    cluster = _eval_cluster(observe_project, "EVAL-SEARCH-ID")
    now = timezone.now()
    wanted, other, rootless = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for minutes, tid in enumerate((wanted, other, rootless)):
        _create_eval_member(
            cluster, trace_id=tid, created_at=now - timedelta(minutes=minutes)
        )
    for tid in (wanted, other):
        search_store.roots[str(tid)] = _root(tid, attrs={"input.value": "billing"})

    project_id = str(observe_project.id)
    rows, total, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=50, offset=0, search=str(wanted)[:13]
    )
    assert total == 1
    assert [row.id for row in rows] == [str(wanted)]

    rows, total, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=50, offset=0, search=str(rootless)
    )
    assert (rows, total) == ([], 0)


def test_eval_traces_tab_total_is_the_same_with_a_search_matching_every_member(
    observe_project, search_store
):
    """``total`` counts only members that get a row, with or without a
    search: a legacy member with no root span and a session with no trace
    are left out of both, and the pages hold every counted row."""
    cluster = _eval_cluster(observe_project, "EVAL-SEARCH-TOTAL")
    now = timezone.now()
    first, rootless, second = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for minutes, tid in enumerate((first, rootless, second)):
        _create_eval_member(
            cluster, trace_id=tid, created_at=now - timedelta(minutes=minutes)
        )
    _create_eval_member(
        cluster, trace_session_id=uuid.uuid4(), created_at=now - timedelta(hours=1)
    )
    for tid in (first, second):
        search_store.roots[str(tid)] = _root(tid, attrs={"input.value": "billing"})

    project_id = str(observe_project.id)
    with patch.object(feed, "_session_rep_trace_map", return_value={}):
        unsearched_pages = [
            feed._fetch_trace_rows(
                cluster.cluster_id, project_id, limit=1, offset=offset
            )
            for offset in (0, 1)
        ]
        searched, searched_total, exact = feed._fetch_trace_rows(
            cluster.cluster_id, project_id, limit=50, offset=0, search="-"
        )

    assert [total for _, total, _ in unsearched_pages] == [2, 2]
    assert [row.id for rows, _, _ in unsearched_pages for row in rows] == [
        str(first),
        str(second),
    ]
    assert (searched_total, exact) == (2, True)
    assert [row.id for row in searched] == [str(first), str(second)]


def test_eval_traces_tab_total_traces_counts_the_listed_traces(
    observe_project, search_store
):
    """``aggregates.total_traces`` is the unsearched ``total``: a legacy
    member with no root span and a session with no trace are in neither.
    The listed traces are read once for both."""
    cluster = _eval_cluster(observe_project, "EVAL-AGG-TOTAL")
    now = timezone.now()
    first, rootless, second = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for minutes, tid in enumerate((first, rootless, second)):
        _create_eval_member(
            cluster, trace_id=tid, created_at=now - timedelta(minutes=minutes)
        )
    _create_eval_member(
        cluster, trace_session_id=uuid.uuid4(), created_at=now - timedelta(hours=1)
    )
    for tid in (first, second):
        search_store.roots[str(tid)] = _root(tid, attrs={"input.value": "billing"})

    with (
        patch.object(feed, "_session_rep_trace_map", return_value={}),
        patch.object(
            feed, "_member_traces_listed", wraps=feed._member_traces_listed
        ) as listed,
    ):
        tab = feed.get_traces_tab(cluster.cluster_id, [str(observe_project.id)])

    assert listed.call_count == 1
    assert (tab.aggregates.total_traces, tab.total) == (2, 2)
    assert [row.id for row in tab.traces] == [str(first), str(second)]


def test_f6_search_matches_a_rootless_trace_by_id_only(omega_issue, search_store):
    report, cluster, _state, _finding = omega_issue
    project_id = str(cluster.project_id)
    trace_id = str(report.trace_id)

    rows, total, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=50, offset=0, search=trace_id[:8]
    )
    assert total == 1
    assert [row.id for row in rows] == [trace_id]
    assert rows[0].input is None

    rows, total, _ = feed._fetch_trace_rows(
        cluster.cluster_id, project_id, limit=50, offset=0, search="refund"
    )
    assert (rows, total) == ([], 0)


def test_eval_traces_tab_search_shows_a_session_by_its_latest_trace_once(
    observe_project, search_store
):
    """A session whose latest trace is also a member of its own is one
    match, not two."""
    cluster = _eval_cluster(observe_project, "EVAL-SEARCH-SESSION")
    now = timezone.now()
    session_id, rep_trace_id, other_trace_id = (uuid.uuid4() for _ in range(3))
    _create_eval_member(
        cluster, trace_session_id=session_id, created_at=now - timedelta(minutes=1)
    )
    _create_eval_member(
        cluster, trace_id=rep_trace_id, created_at=now - timedelta(minutes=5)
    )
    _create_eval_member(
        cluster, trace_id=other_trace_id, created_at=now - timedelta(minutes=10)
    )
    for tid in (rep_trace_id, other_trace_id):
        search_store.roots[str(tid)] = _root(tid, attrs={"input.value": "a refund"})

    project_id = str(observe_project.id)
    with patch.object(
        feed,
        "_session_rep_trace_map",
        return_value={str(session_id): str(rep_trace_id)},
    ):
        rows, total, _ = feed._fetch_trace_rows(
            cluster.cluster_id, project_id, limit=50, offset=0, search="refund"
        )

    assert total == 2
    assert [row.id for row in rows] == [str(rep_trace_id), str(other_trace_id)]
