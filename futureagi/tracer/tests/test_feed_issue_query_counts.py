"""Read budgets for the issue header counts and overview comparison cards."""

from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.models.trace_grouping import TraceGroupingIssueState, TraceGroupingScope
from tracer.models.trace_investigation import (
    TraceInvestigationFinding,
    TraceInvestigationGroupingStatus,
)
from tracer.queries import feed
from tracer.serializers.feed import OverviewResponseSerializer
from tracer.tests.test_grouping_snapshot import _saved_report


@pytest.fixture
def issue(observe_project):
    return TraceErrorGroup.objects.create(
        project=observe_project,
        cluster_id="eval-example",
        source=ClusterSource.EVAL,
        error_type="eval",
        issue_group="Example eval",
    )


def test_detail_reads_members_once_for_both_counts(issue, django_assert_num_queries):
    trace, session, turn = (str(uuid4()) for _ in range(3))
    ErrorClusterTraces.objects.create(cluster=issue, trace_id=trace)
    ErrorClusterTraces.objects.create(cluster=issue, trace_session_id=session)
    project = str(issue.project_id)
    with (
        patch.object(feed, "get_reader") as get_reader,
        patch.object(feed, "_fetch_trends_batch", return_value={}),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
        patch.object(feed, "is_voice_project", return_value=False),
    ):
        reader = get_reader.return_value.__enter__.return_value
        reader.session_trace_ids_map.return_value = {session: [turn]}
        reader.per_trace_root_span_start_times.return_value = {}
        reader.distinct_end_users_by_trace_ids.return_value = {
            trace: {"u1"},
            turn: {"u1", "u2"},
        }
        reader.trace_session_ids_by_trace_ids.return_value = {trace: session}
        # One project-scoped issue read and one shared membership projection.
        with django_assert_num_queries(2):
            detail = feed.get_cluster_detail(issue.cluster_id, [project])

    assert detail is not None
    assert detail.row.users_affected == 2
    assert detail.row.sessions == 1
    reader.trace_session_ids_by_trace_ids.assert_called_once_with([trace], [project])


def test_overview_reads_each_cohort_once_for_both_metrics(issue):
    failing = [str(uuid4()) for _ in range(6)]
    passing = [str(uuid4()) for _ in range(6)]
    for tid in failing:
        ErrorClusterTraces.objects.create(cluster=issue, trace_id=tid)
    project = str(issue.project_id)
    samples = dict.fromkeys(failing, (2000, 80, 20))
    samples.update(dict.fromkeys(passing, (500, 10, 10)))

    def totals(ids, projects):
        assert projects == [project]
        return {tid: samples[tid] for tid in ids}

    with (
        patch.object(feed, "_passing_baseline_trace_ids", return_value=passing),
        patch.object(feed, "_root_input_texts", return_value={}),
        patch.object(feed, "_is_omega_group", wraps=feed._is_omega_group) as group_mode,
        patch.object(feed, "get_reader") as get_reader,
    ):
        reader = get_reader.return_value.__enter__.return_value
        reader.roots_by_trace_ids.return_value = []
        reader.totals_by_trace_ids.side_effect = totals
        overview = feed.get_overview(issue.cluster_id, [project])

    assert overview is not None
    assert overview.representative_total == len(failing)
    assert [(card.title, card.value) for card in overview.pattern_summary.insights] == [
        ("Token usage", "~100"),
        ("Latency shift", "~2.0s"),
    ]
    calls = reader.totals_by_trace_ids.call_args_list
    assert [set(call.args[0]) for call in calls] == [set(failing), set(passing)]
    group_mode.assert_called_once_with(issue.cluster_id, project)


def _seed_members_on_two_days(issue) -> dict[str, set[str]]:
    """Three members today (u1, u2) and one yesterday (u1); u1 hits both days."""
    users = {
        str(uuid4()): {"u1"},
        str(uuid4()): {"u2"},
        str(uuid4()): set(),
        str(uuid4()): {"u1"},
    }
    tids = list(users)
    for tid in tids:
        ErrorClusterTraces.objects.create(cluster=issue, trace_id=tid)
    ErrorClusterTraces.objects.filter(trace_id=tids[-1]).update(
        created_at=timezone.now() - timedelta(days=1)
    )
    return users


def _users_reader(get_reader, users: dict[str, set[str]], project: str):
    def distinct_end_users(ids, projects):
        assert projects == [project]
        return {tid: users[tid] for tid in ids if tid in users}

    reader = get_reader.return_value.__enter__.return_value
    reader.roots_by_trace_ids.return_value = []
    reader.totals_by_trace_ids.return_value = {}
    reader.distinct_end_users_by_trace_ids.side_effect = distinct_end_users
    return reader


def test_overview_counts_distinct_users_per_day_and_once_in_window(issue):
    project = str(issue.project_id)
    users = _seed_members_on_two_days(issue)
    with (
        patch.object(feed, "_passing_baseline_trace_ids", return_value=[]),
        patch.object(feed, "_root_input_texts", return_value={}),
        patch.object(feed, "get_reader") as get_reader,
    ):
        _users_reader(get_reader, users, project)
        overview = feed.get_overview(issue.cluster_id, [project])

    assert overview is not None
    points = overview.events_over_time
    assert [(p.errors, p.users) for p in points] == [(1, 1), (3, 2)]
    # u1 is hit on both days: the window counts them once (2, not 3).
    assert overview.users_in_window == 2
    assert OverviewResponseSerializer(overview).data["users_in_window"] == 2


def test_overview_and_trends_users_agree(issue):
    project = str(issue.project_id)
    users = _seed_members_on_two_days(issue)
    with (
        patch.object(feed, "_passing_baseline_trace_ids", return_value=[]),
        patch.object(feed, "_root_input_texts", return_value={}),
        patch.object(feed, "_project_scope_total", return_value=0),
        patch.object(feed, "get_reader") as get_reader,
    ):
        _users_reader(get_reader, users, project)
        overview = feed.get_overview(issue.cluster_id, [project])
        trend_points = feed._fetch_events_over_time_with_passing(
            issue.cluster_id, project, 14
        )
        metrics = feed._fetch_trend_metrics(issue.cluster_id, project, 14)

    assert overview is not None
    trend_users = {p.date: p.users for p in trend_points}
    assert {p.date: p.users for p in overview.events_over_time} == trend_users
    affected = next(m for m in metrics if m.label == "Affected users")
    assert overview.users_in_window == int(affected.value)


@pytest.fixture
def omega_issue_with_repeated_findings(observe_project):
    """An Omega issue whose one trace carries three findings, one member row each."""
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
        cluster_id="FEED-REPEATED-1",
        error_type="investigation_finding",
        issue_group="Investigation findings",
        title="Incorrect refund amount",
    )
    TraceGroupingIssueState.objects.create(scope=scope, cluster=cluster)
    first = report.findings.get(finding_id="finding-1")
    first.cluster = cluster
    first.save(update_fields=["cluster", "updated_at"])
    findings = [first]
    for ordinal in (1, 2):
        findings.append(
            TraceInvestigationFinding.objects.create(
                id=uuid4(),
                report=report,
                finding_id=f"repeat-{ordinal}",
                ordinal=ordinal,
                statement=f"Repeated finding {ordinal}",
                cluster=cluster,
            )
        )
    for finding in findings:
        ErrorClusterTraces.objects.create(
            cluster=cluster, trace_id=report.trace_id, finding=finding
        )
    return report, cluster, findings


def test_repeated_findings_give_one_member_key(omega_issue_with_repeated_findings):
    report, cluster, findings = omega_issue_with_repeated_findings
    # Three current member rows: one per finding on the same trace.
    assert feed._current_memberships().filter(cluster=cluster).count() == len(findings)

    keys = feed._cluster_member_keys([str(cluster.pk)])

    # The counts read one key per member, not one row per finding.
    assert keys == [(report.trace_id, None, cluster.pk, cluster.project_id)]
    project = str(cluster.project_id)
    trace = str(report.trace_id)
    with patch.object(feed, "get_reader") as get_reader:
        reader = get_reader.return_value.__enter__.return_value
        reader.distinct_end_users_by_trace_ids.return_value = {trace: {"u1"}}
        reader.trace_session_ids_by_trace_ids.return_value = {trace: "s1"}
        users, sessions = feed._user_and_session_counts([str(cluster.pk)])

    assert users == {str(cluster.pk): 1}
    assert sessions == {str(cluster.pk): 1}
    reader.trace_session_ids_by_trace_ids.assert_called_once_with([trace], [project])


def test_representative_traces_check_grouping_once_on_a_filled_page(
    omega_issue_with_repeated_findings,
):
    report, cluster, findings = omega_issue_with_repeated_findings
    project = str(cluster.project_id)
    trace = str(report.trace_id)
    with (
        patch.object(feed, "_is_omega_group", wraps=feed._is_omega_group) as group_mode,
        patch.object(
            feed,
            "_cluster_findings_by_trace",
            wraps=feed._cluster_findings_by_trace,
        ) as selected,
        # No CH root: an Omega member still makes a card, so the page is not empty.
        patch.object(feed, "_get_root_spans_batch", return_value={}),
        patch.object(feed, "_get_trace_totals_batch", return_value={}),
        patch.object(feed, "_get_trace_costs_batch", return_value={}),
        patch.object(feed, "_get_trace_scores_batch", return_value={}),
        patch.object(feed, "_get_investigation_reports_batch", return_value={}),
        patch.object(feed, "_finding_span_context", return_value={}),
        patch.object(feed, "_trace_judges_batch", return_value={}),
        patch.object(feed, "_session_judges_batch", return_value={}),
        patch.object(feed, "_build_representative_trace") as build,
    ):
        cards = feed._fetch_representative_traces(
            cluster.cluster_id, project, limit=20, pass_reel=[], highlight_terms=[]
        )

    # One card for the trace, however many findings it carries.
    assert cards == [build.return_value]
    trace_shim = build.call_args.args[0]
    assert str(trace_shim.id) == trace
    shown = build.call_args.kwargs["selected_findings"]
    assert [finding.id for finding, _ in shown] == [finding.id for finding in findings]
    # The grouping mode is read once and reused for the page, the unavailable-row
    # rule and the findings read.
    group_mode.assert_called_once_with(cluster.cluster_id, project)
    selected.assert_called_once_with(cluster.cluster_id, project, [trace])
