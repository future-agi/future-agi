"""Read budgets for the issue list, header counts and overview comparison cards."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from django.utils import timezone

from tracer.models.observability_provider import ProviderChoices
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
from tracer.tests.test_feed_voice_provider import _make_cluster, _make_voice_project
from tracer.tests.test_grouping_snapshot import _saved_report
from tracer.types.feed_types import FeedListResponse, TrendPoint
from tracer.utils import shared_trace_projection


def _week(now: datetime, *, days_ago: dict[int, int] | None = None) -> list[TrendPoint]:
    """The list's 7 zero-filled UTC days ending on `now`'s date."""
    today = datetime.combine(
        now.astimezone(UTC).date(), datetime.min.time(), tzinfo=UTC
    )
    counts = days_ago or {}
    return [
        TrendPoint(today - timedelta(days=ago), counts.get(ago, 0))
        for ago in range(6, -1, -1)
    ]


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


def _search_2500_members(issue, *, offset, prefilter_hits, search="refund", tab=False):
    """Search ``search`` across 2,500 members whose roots all say "a refund
    request"; the ClickHouse prefilter keeps the members ``prefilter_hits``
    picks. With ``tab``, through the whole Traces tab (``get_traces_tab``).
    Returns the result, the reader, the gate and the project."""
    trace_ids = [str(uuid4()) for _ in range(2_500)]
    ErrorClusterTraces.objects.bulk_create(
        [ErrorClusterTraces(cluster=issue, trace_id=tid) for tid in trace_ids]
    )
    kept = {tid for index, tid in enumerate(trace_ids) if prefilter_hits(index)}
    project = str(issue.project_id)

    def roots(ids, **_kwargs):
        return [
            SimpleNamespace(
                trace_id=tid,
                attrs_string={"input.value": "a refund request"},
                input=None,
                start_time=None,
            )
            for tid in ids
        ]

    with (
        patch.object(feed, "get_reader") as get_reader,
        patch.object(
            feed, "_feed_recording_gate", wraps=feed._feed_recording_gate
        ) as gate,
        patch.object(feed, "_get_trace_totals_batch", return_value={}),
        patch.object(feed, "_get_trace_costs_batch", return_value={}),
        patch.object(feed, "_get_trace_scores_batch", return_value={}),
        patch.object(feed, "_get_investigation_reports_batch", return_value={}),
        patch.object(feed, "_session_judges_batch", return_value={}),
    ):
        reader = get_reader.return_value.__enter__.return_value
        reader.root_trace_ids_matching.side_effect = lambda ids, needle, project_id: [
            tid for tid in ids if tid in kept
        ]
        reader.roots_by_trace_ids.side_effect = roots
        reader.root_ids_by_trace_ids.side_effect = lambda ids, project_ids: {
            tid: (f"root-{tid}", project_ids[0]) for tid in ids
        }
        if tab:
            with patch.object(feed, "_issue_avg_eval_score", return_value=None):
                result = feed.get_traces_tab(
                    issue.cluster_id,
                    [project],
                    limit=50,
                    offset=offset,
                    search=search,
                )
        else:
            result = feed._fetch_trace_rows(
                issue.cluster_id, project, limit=50, offset=offset, search=search
            )
    return result, reader, gate, project


@pytest.mark.parametrize(
    ("offset", "confirm_reads", "total"),
    [
        # One match past the page: the first 200 candidates are enough.
        (0, 1, 200),
        # A deeper page needs 351 matches: two batches of 200.
        (300, 2, 400),
    ],
)
def test_traces_search_stops_one_match_past_the_page(
    issue, offset, confirm_reads, total
):
    """A search every one of 2,500 members matches reads only the first
    1,000-member prefilter and the 200-root batches that reach one match
    past the page, plus the page's own two root reads; ``total`` is then a
    lower bound past the page, so a next page is offered."""
    (rows, found, exact), reader, gate, project = _search_2500_members(
        issue, offset=offset, prefilter_hits=lambda _index: True
    )

    assert (found, exact) == (total, False)
    assert found > offset + 50
    assert len(rows) == 50
    prefilter = reader.root_trace_ids_matching.call_args_list
    assert [len(call.args[0]) for call in prefilter] == [1000]
    assert {call.kwargs["project_id"] for call in prefilter} == {project}
    assert reader.roots_by_trace_ids.call_count == confirm_reads + 2
    gate.assert_called_once()


def test_traces_search_with_few_matches_counts_them_exactly(issue):
    """A needle five of 2,500 members match walks every member: one
    prefilter per 1,000, the candidates confirmed together in one root read
    plus the page's two, and an exact ``total``."""
    (rows, found, exact), reader, gate, _project = _search_2500_members(
        issue, offset=0, prefilter_hits=lambda index: index % 500 == 0
    )

    assert (found, exact) == (5, True)
    assert len(rows) == 5
    prefilter = reader.root_trace_ids_matching.call_args_list
    assert [len(call.args[0]) for call in prefilter] == [1000, 1000, 500]
    assert reader.roots_by_trace_ids.call_count == 1 + 2
    gate.assert_called_once()


@pytest.mark.parametrize(
    ("search", "content_reads", "total"),
    [
        # Unsearched: only the page's own two root reads.
        ("", 2, 2_500),
        # Searched: one 200-candidate confirmation read, then the page's two.
        ("refund", 1 + 2, 200),
    ],
)
def test_traces_tab_lists_every_member_by_root_id_only(
    issue, search, content_reads, total
):
    """The whole Traces tab of a 2,500-member issue lists its traces with one
    ids-only root read per 1,000 members, searched or not; root content is
    read only for the page and a search's confirmation batches."""
    tab, reader, gate, project = _search_2500_members(
        issue,
        offset=0,
        prefilter_hits=lambda _index: True,
        search=search,
        tab=True,
    )

    assert tab.aggregates.total_traces == 2_500
    assert (tab.total, len(tab.traces)) == (total, 50)
    id_reads = reader.root_ids_by_trace_ids.call_args_list
    assert [len(call.args[0]) for call in id_reads] == [1000, 1000, 500]
    assert {tuple(call.args[1]) for call in id_reads} == {(project,)}
    assert reader.roots_by_trace_ids.call_count == content_reads
    gate.assert_called_once()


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


def test_shared_overview_keeps_users_in_window_under_hide_io(issue, monkeypatch):
    project = str(issue.project_id)
    users = _seed_members_on_two_days(issue)
    with (
        patch.object(feed, "_passing_baseline_trace_ids", return_value=[]),
        patch.object(feed, "_root_input_texts", return_value={}),
        patch.object(feed, "get_reader") as get_reader,
    ):
        _users_reader(get_reader, users, project)
        overview = feed.get_overview(issue.cluster_id, [project])
    monkeypatch.setattr(shared_trace_projection, "_policy_mode", lambda _pid: "hide_io")

    shared = shared_trace_projection.project_shared_feed_payload(
        {"overview": OverviewResponseSerializer(overview).data}, project
    )

    # A structural count, like the per-day users it sums: never hidden.
    users_in_window = shared["overview"]["users_in_window"]
    assert isinstance(users_in_window, int)
    assert users_in_window == 2
    assert [p["users"] for p in shared["overview"]["events_over_time"]] == [1, 2]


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


def test_list_reuses_members_for_trends_counts_and_latest(
    omega_issue_with_repeated_findings, issue, django_assert_num_queries
):
    report, omega, findings = omega_issue_with_repeated_findings
    project = str(issue.project_id)
    trace = str(report.trace_id)
    older, newer, session = (str(uuid4()) for _ in range(3))
    now = report.recorded_at + timedelta(days=1)
    cutoff = now - timedelta(days=14)
    issue.error_count = 5
    issue.rca_synthesis = "Check   the input."
    issue.save(update_fields=["error_count", "rca_synthesis"])
    off_page = TraceErrorGroup.objects.create(
        project=issue.project,
        cluster_id="off-page",
        error_type="eval",
        issue_group="Example eval",
        error_count=10,
    )
    ErrorClusterTraces.objects.create(cluster=off_page, trace_id=uuid4())
    # A junction without a current finding is outside the Omega issue.
    ErrorClusterTraces.objects.create(cluster=omega, trace_id=uuid4())
    for tid, at in (
        (older, cutoff - timedelta(microseconds=1)),
        (newer, cutoff),
        (older, now - timedelta(hours=1)),
        (newer, now),
    ):
        member = ErrorClusterTraces.objects.create(cluster=issue, trace_id=tid)
        ErrorClusterTraces.objects.filter(pk=member.pk).update(created_at=at)
    # A newer session contributes users, but the direct trace stays the link.
    member = ErrorClusterTraces.objects.create(cluster=issue, trace_session_id=session)
    ErrorClusterTraces.objects.filter(pk=member.pk).update(
        created_at=now + timedelta(minutes=1)
    )

    stages = Mock()
    with (
        timezone.override(UTC),
        patch.object(timezone, "now", return_value=now),
        patch.object(feed, "get_reader") as get_reader,
    ):
        reader = get_reader.return_value.__enter__.return_value
        reader.session_trace_ids_map.return_value = {session: [trace]}
        reader.distinct_end_users_by_trace_ids.return_value = {
            older: {"a"},
            newer: {"a", "b"},
            trace: {"c"},
        }
        reader.trace_session_ids_by_trace_ids.return_value = {
            older: session,
            newer: "other",
            trace: session,
        }
        # Count, page, grouped memberships and voice projects.
        with django_assert_num_queries(4):
            page = feed.list_clusters(
                [project], sort_by="error_count", limit=2, offset=1, stages=stages
            )

    assert page == FeedListResponse(
        data=[
            feed._row_from_cluster(
                issue,
                # Occurrences 14 days back fall outside the 7 UTC days.
                trends=_week(now, days_ago={0: 3}),
                users_affected=3,
                sessions=2,
                latest_trace_id=newer,
                root_cause_preview="Check the input.",
                events_7d=3,
            ),
            feed._row_from_cluster(
                omega,
                trends=_week(now, days_ago={1: len(findings)}),
                users_affected=1,
                sessions=1,
                latest_trace_id=trace,
                events_7d=len(findings),
            ),
        ],
        total=3,
        limit=2,
        offset=1,
    )
    stages.members_selected.assert_called_once_with(4)
    reader.session_trace_ids_map.assert_called_once_with(project, [session])
    reader.per_trace_root_span_start_times.assert_not_called()
    reader.distinct_end_users_by_trace_ids.assert_called_once()
    tids, projects = reader.distinct_end_users_by_trace_ids.call_args.args
    assert set(tids) == {older, newer, trace}
    assert projects == [project]


@pytest.mark.parametrize("provider", [ProviderChoices.RETELL, ""])
def test_list_reuses_session_turns_per_project(
    issue, organization, workspace, django_assert_num_queries, provider
):
    voice = _make_voice_project(organization, workspace, provider)
    other = _make_cluster(voice, "voice-issue")
    text_pid, voice_pid = str(issue.project_id), str(voice.pk)
    session, prior, first, last, turn = (str(uuid4()) for _ in range(5))
    now = timezone.now()
    for cluster, sid, days in (
        (issue, prior, 30),
        (issue, session, 20),
        (other, session, 15),
    ):
        member = ErrorClusterTraces.objects.create(
            cluster=cluster, trace_session_id=sid
        )
        ErrorClusterTraces.objects.filter(pk=member.pk).update(
            created_at=now - timedelta(days=days)
        )

    turns = {
        voice_pid: {session: [turn]},
        text_pid: {prior: ["old-turn"], session: [first, last]},
    }

    with patch.object(feed, "get_reader") as get_reader:
        reader = get_reader.return_value.__enter__.return_value
        reader.session_trace_ids_map.side_effect = lambda pid, sids: {
            sid: turns[pid][sid] for sid in sids
        }
        reader.distinct_end_users_by_trace_ids.return_value = {
            "old-turn": {"a"},
            first: {"b"},
            last: {"c"},
            turn: {"d"},
        }
        reader.per_trace_root_span_start_times.return_value = {
            first: now - timedelta(hours=1),
            last: now,
        }
        with django_assert_num_queries(4):
            page = feed.list_clusters([text_pid, voice_pid], sort_by="error_count")

    assert page == FeedListResponse(
        data=[
            feed._row_from_cluster(
                other,
                trends=_week(now),
                users_affected=1,
                sessions=1,
                latest_trace_id=turn,
                modality="voice",
                voice_provider=provider or None,
                events_7d=0,
            ),
            feed._row_from_cluster(
                issue,
                trends=_week(now),
                users_affected=3,
                sessions=2,
                latest_trace_id=last,
                events_7d=0,
            ),
        ],
        total=2,
        limit=25,
        offset=0,
    )
    calls = reader.session_trace_ids_map.call_args_list
    assert len(calls) == 2
    assert {call.args[0]: set(call.args[1]) for call in calls} == {
        text_pid: {prior, session},
        voice_pid: {session},
    }
    reader.trace_session_ids_by_trace_ids.assert_not_called()
    reader.per_trace_root_span_start_times.assert_called_once()
    tids, projects = reader.per_trace_root_span_start_times.call_args.args
    assert set(tids) == {first, last}
    assert projects == [text_pid]


@pytest.mark.parametrize(
    ("offset", "search", "total"), [(1, None, 1), (0, "absent", 0)]
)
def test_empty_list_stops_at_the_count(
    issue, django_assert_num_queries, offset, search, total
):
    stages = Mock()
    with (
        patch.object(feed, "get_reader") as get_reader,
        django_assert_num_queries(1),
    ):
        page = feed.list_clusters(
            [str(issue.project_id)],
            search=search,
            limit=7,
            offset=offset,
            stages=stages,
        )

    assert page == FeedListResponse(data=[], total=total, limit=7, offset=offset)
    get_reader.assert_not_called()
    stages.page_selected.assert_called_once_with(0)
    stages.members_selected.assert_not_called()
    stages.move.assert_not_called()
    assert stages.outcome == "empty_page"
