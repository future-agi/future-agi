"""Eval issues are scored by their own eval; nothing measured reads as no data, not 0.

An eval issue groups failures of one eval config at one unit (trace or span).
Scoring it from span-level evals gave a trace-target eval issue no score, which
the Traces and Trends tabs then showed as 0.00.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.queries import feed
from tracer.serializers.feed import ScoreTrendSerializer

pytestmark = pytest.mark.django_db


def _eval(
    cfg,
    span,
    score,
    *,
    target_type=EvalTargetType.TRACE,
    explanation="the agent repeated the question",
):
    # Trace-target rows carry the root span too; EvalLogger.save() enforces it.
    return EvalLogger.objects.create(
        trace=span.trace,
        observation_span=span,
        custom_eval_config=cfg,
        target_type=target_type,
        output_float=score,
        eval_explanation=explanation,
        # Distinct per row: two live evals on one (task, unit, config) collide
        # on the live work-item unique index.
        eval_task_id=f"et-{EvalLogger.objects.count() + 1}",
    )


def _members_without_ch(trace_ids, *_args, **_kwargs):
    return {str(t): feed._CHTraceShim(str(t), None) for t in trace_ids}


@pytest.fixture
def no_clickhouse():
    """Stub the CH-backed reads; the eval scores under test live in PG."""
    with (
        patch.object(feed, "_resolve_member_traces", side_effect=_members_without_ch),
        patch.object(feed, "_get_trace_totals_batch", return_value={}),
        patch.object(feed, "_get_trace_costs_batch", return_value={}),
        patch.object(feed, "_get_root_spans_batch", return_value={}),
        patch.object(feed, "_get_investigation_reports_batch", return_value={}),
        patch.object(feed, "_session_judges_batch", return_value={}),
        patch.object(feed, "_users_affected_in_window", return_value=0),
        patch.object(feed, "_project_scope_total", return_value=10),
        patch.object(feed, "_fetch_latest_trace_id_batch", return_value={}),
    ):
        yield


@pytest.fixture
def trace_eval_issue(project, trace, observation_span, custom_eval_config):
    """A trace-target eval issue whose trace ALSO carries a span eval at 1.0.

    The span eval is the trap: a span-only read scores this issue 1.0.
    """
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="E-SCORE-1",
        error_type="eval",
        issue_group=custom_eval_config.name,
        source=ClusterSource.EVAL,
        eval_target_type=EvalTargetType.TRACE,
        eval_config=custom_eval_config,
    )
    failing = _eval(custom_eval_config, observation_span, 0.4)
    _eval(custom_eval_config, observation_span, 1.0, target_type=EvalTargetType.SPAN)
    ErrorClusterTraces.objects.create(cluster=cluster, trace=trace, eval_logger=failing)
    return cluster


def test_traces_tab_scores_trace_eval_issue_with_its_own_eval(
    trace_eval_issue, no_clickhouse
):
    project_id = str(trace_eval_issue.project_id)

    tab = feed.get_traces_tab(trace_eval_issue.cluster_id, [project_id])

    assert tab.aggregates.avg_score == pytest.approx(0.4)
    assert [row.score for row in tab.traces] == [pytest.approx(0.4)]
    # No call or conversation was recorded: turns are absent, not zero.
    assert tab.aggregates.avg_turns is None


def test_scanner_issue_keeps_the_span_average(
    project, trace, observation_span, custom_eval_config, no_clickhouse
):
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="S-SCORE-1",
        error_type="scanner",
        issue_group="Tool Failures",
        source=ClusterSource.SCANNER,
    )
    _eval(custom_eval_config, observation_span, 0.4)
    _eval(custom_eval_config, observation_span, 1.0, target_type=EvalTargetType.SPAN)
    ErrorClusterTraces.objects.create(cluster=cluster, trace=trace)

    tab = feed.get_traces_tab(cluster.cluster_id, [str(project.id)])

    assert tab.aggregates.avg_score == pytest.approx(1.0)


def test_issue_with_no_scored_eval_reports_none_not_zero(project, trace, no_clickhouse):
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="S-SCORE-2",
        error_type="scanner",
        issue_group="Tool Failures",
        source=ClusterSource.SCANNER,
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace=trace)

    tab = feed.get_traces_tab(cluster.cluster_id, [str(project.id)])

    assert tab.aggregates.avg_score is None
    assert tab.aggregates.avg_turns is None


def test_trend_score_uses_the_issue_eval_inside_the_window(
    trace_eval_issue, no_clickhouse
):
    metrics = feed._fetch_trend_metrics(
        trace_eval_issue.cluster_id, str(trace_eval_issue.project_id), days=14
    )

    score = next(m for m in metrics if m.label == "Avg eval score")
    assert score.value == "0.40"


def test_trend_score_is_no_data_when_the_issue_was_quiet_all_window(
    trace_eval_issue, no_clickhouse
):
    quiet_until = timezone.now() + timedelta(days=30)
    with patch.object(feed.timezone, "now", return_value=quiet_until):
        metrics = feed._fetch_trend_metrics(
            trace_eval_issue.cluster_id, str(trace_eval_issue.project_id), days=14
        )

    score = next(m for m in metrics if m.label == "Avg eval score")
    assert score.value == feed._NO_DATA
    assert score.delta == 0.0


def test_sidebar_eval_score_uses_the_issue_eval(trace_eval_issue, no_clickhouse):
    trace_ids, _sessions = feed._cluster_member_ids(
        trace_eval_issue.cluster_id, str(trace_eval_issue.project_id)
    )

    meta = feed._fetch_sidebar_ai_metadata(trace_eval_issue, trace_ids)

    assert meta.eval_score == pytest.approx(0.4)


def test_overview_scores_the_issue_by_its_own_eval(trace_eval_issue, no_clickhouse):
    with (
        patch.object(feed, "_fetch_events_over_time", return_value=([], 0)),
        patch.object(
            feed, "_fetch_pattern_summary", return_value=feed.PatternSummary()
        ),
        patch.object(feed, "_fetch_success_trace_pass_reel", return_value=[]),
        patch.object(feed, "_cluster_highlight_terms", return_value=[]),
    ):
        overview = feed.get_overview(
            trace_eval_issue.cluster_id, [str(trace_eval_issue.project_id)]
        )

    assert [t.summary.eval_score for t in overview.representative_traces] == [
        pytest.approx(0.4)
    ]


def test_score_chart_reads_the_same_evals_as_the_score_card(
    trace_eval_issue, no_clickhouse
):
    trends = feed._fetch_score_trends(
        trace_eval_issue, 14, project_id=str(trace_eval_issue.project_id)
    )

    # The 1.0 span eval on the same trace is not this issue's eval.
    assert [t.current for t in trends] == [pytest.approx(0.4)]


def test_score_chart_keeps_a_member_that_joined_in_the_window_with_an_old_eval(
    trace_eval_issue, no_clickhouse
):
    EvalLogger.objects.filter(
        target_type=EvalTargetType.TRACE,
        custom_eval_config=trace_eval_issue.eval_config,
    ).update(created_at=timezone.now() - timedelta(days=60))

    trends = feed._fetch_score_trends(
        trace_eval_issue, 14, project_id=str(trace_eval_issue.project_id)
    )

    assert [t.current for t in trends] == [pytest.approx(0.4)]


# --- The judge card quotes the issue's own eval -----------------------------


def _overview_cards(cluster):
    with (
        patch.object(feed, "_fetch_events_over_time", return_value=([], 0)),
        patch.object(
            feed, "_fetch_pattern_summary", return_value=feed.PatternSummary()
        ),
        patch.object(feed, "_fetch_success_trace_pass_reel", return_value=[]),
        patch.object(feed, "_cluster_highlight_terms", return_value=[]),
    ):
        overview = feed.get_overview(cluster.cluster_id, [str(cluster.project_id)])
    return overview.representative_traces


def _issue(project, trace, cluster_id, *, source, eval_config=None, member=None):
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id=cluster_id,
        error_type="eval" if source == ClusterSource.EVAL else "scanner",
        issue_group=eval_config.name if eval_config else "Tool Failures",
        source=source,
        eval_target_type=EvalTargetType.TRACE if eval_config else None,
        eval_config=eval_config,
    )
    ErrorClusterTraces.objects.create(cluster=cluster, trace=trace, eval_logger=member)
    return cluster


@pytest.fixture
def config_b(project, custom_eval_config):
    return CustomEvalConfig.objects.create(
        name="Tone",
        project=project,
        eval_template=custom_eval_config.eval_template,
        config={"threshold": 0.8},
        mapping={"input": "input", "output": "output"},
        filters={},
    )


@pytest.fixture
def two_evals_on_one_trace(observation_span, custom_eval_config, config_b):
    """Eval A fails the trace at 0.4; eval B fails it lower, at 0.1."""
    a_row = _eval(custom_eval_config, observation_span, 0.4, explanation="A-reason")
    _eval(config_b, observation_span, 0.1, explanation="B-reason")
    return a_row


def test_overview_judge_reason_is_the_issue_eval(
    project, trace, custom_eval_config, two_evals_on_one_trace, no_clickhouse
):
    cluster = _issue(
        project,
        trace,
        "E-JUDGE-1",
        source=ClusterSource.EVAL,
        eval_config=custom_eval_config,
        member=two_evals_on_one_trace,
    )

    [card] = _overview_cards(cluster)

    assert card.evidence.judge_reason == "A-reason"
    assert card.evidence.score == pytest.approx(0.4)
    assert card.evidence.score == card.summary.eval_score


def test_overview_judge_ignores_the_issue_eval_at_another_unit(
    project, trace, observation_span, custom_eval_config, no_clickhouse
):
    failing = _eval(
        custom_eval_config, observation_span, 0.4, explanation="A-trace-reason"
    )
    _eval(
        custom_eval_config,
        observation_span,
        0.2,
        target_type=EvalTargetType.SPAN,
        explanation="A-span-reason",
    )
    cluster = _issue(
        project,
        trace,
        "E-JUDGE-2",
        source=ClusterSource.EVAL,
        eval_config=custom_eval_config,
        member=failing,
    )

    [card] = _overview_cards(cluster)

    assert card.evidence.judge_reason == "A-trace-reason"
    assert card.evidence.score == pytest.approx(0.4)
    assert card.evidence.score == card.summary.eval_score


def test_scanner_issue_judge_keeps_lowest_eval(
    project, trace, two_evals_on_one_trace, no_clickhouse
):
    cluster = _issue(project, trace, "S-JUDGE-1", source=ClusterSource.SCANNER)

    [card] = _overview_cards(cluster)

    assert card.evidence.judge_reason == "B-reason"


def test_trace_judges_batch_filters_to_the_issue_rows(
    project, trace, custom_eval_config, two_evals_on_one_trace
):
    cluster = _issue(
        project,
        trace,
        "E-JUDGE-3",
        source=ClusterSource.EVAL,
        eval_config=custom_eval_config,
        member=two_evals_on_one_trace,
    )
    tid = str(trace.id)

    scoped = feed._trace_judges_batch(
        [tid], project_id=str(project.id), rows_q=feed.eval_issue_rows_q(cluster)
    )
    unscoped = feed._trace_judges_batch([tid], project_id=str(project.id))

    assert scoped[tid] == ("A-reason", pytest.approx(0.4))
    assert unscoped[tid] == ("B-reason", pytest.approx(0.1))


def test_trend_error_rate_counts_each_failing_trace_once(
    project, observation_span, custom_eval_config, no_clickhouse
):
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="E-RATE-DISTINCT",
        error_type="eval",
        issue_group=custom_eval_config.name,
        source=ClusterSource.EVAL,
        eval_target_type=EvalTargetType.SPAN,
        eval_config=custom_eval_config,
    )
    trace_a = uuid.uuid4()
    trace_b = uuid.uuid4()
    for _ in range(3):
        ev = _eval(
            custom_eval_config,
            observation_span,
            0.0,
            target_type=EvalTargetType.SPAN,
        )
        ErrorClusterTraces.objects.create(
            cluster=cluster, trace_id=trace_a, eval_logger=ev
        )
    ev_b = _eval(
        custom_eval_config,
        observation_span,
        0.0,
        target_type=EvalTargetType.SPAN,
    )
    ErrorClusterTraces.objects.create(
        cluster=cluster, trace_id=trace_b, eval_logger=ev_b
    )

    with patch.object(feed, "_project_scope_total", return_value=2):
        metrics = feed._fetch_trend_metrics(cluster.cluster_id, str(project.id), 14)

    assert metrics[0].label == "Error rate"
    assert metrics[0].value == "100%"


def test_scanner_trend_error_rate_counts_traces_not_spans(project, no_clickhouse):
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="S-RATE-DISTINCT",
        error_type="scanner",
        issue_group="Tool Failures",
        source=ClusterSource.SCANNER,
    )
    trace_a = uuid.uuid4()
    for _ in range(2):
        ErrorClusterTraces.objects.create(
            cluster=cluster, trace_id=trace_a, span_id=uuid.uuid4()
        )

    with patch.object(feed, "_project_scope_total", return_value=1):
        metrics = feed._fetch_trend_metrics(cluster.cluster_id, str(project.id), 14)

    assert metrics[0].label == "Error rate"
    assert metrics[0].value == "100%"


def test_score_trends_current_only_leaves_prev_none(trace_eval_issue, no_clickhouse):
    trends = feed._fetch_score_trends(
        trace_eval_issue, 14, project_id=str(trace_eval_issue.project_id)
    )

    assert len(trends) == 1
    assert trends[0].current == pytest.approx(0.4)
    assert trends[0].prev is None


def test_score_trends_prev_only_leaves_current_none(trace_eval_issue, no_clickhouse):
    ErrorClusterTraces.objects.filter(cluster=trace_eval_issue).update(
        created_at=timezone.now() - timedelta(days=10)
    )

    trends = feed._fetch_score_trends(
        trace_eval_issue, 14, project_id=str(trace_eval_issue.project_id)
    )

    assert len(trends) == 1
    assert trends[0].current is None
    assert trends[0].prev == pytest.approx(0.4)


def test_score_trends_both_halves_use_membership_occurrence_time(
    project, project_version, trace_eval_issue, custom_eval_config, no_clickhouse
):
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.trace import Trace

    now = timezone.now()
    prev_trace = Trace.objects.create(
        project=project,
        project_version=project_version,
        name="Prev Trace",
    )
    prev_span = ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=prev_trace,
        name="prev-root",
        observation_type="llm",
        start_time=now - timedelta(days=10, seconds=5),
        end_time=now - timedelta(days=10),
    )
    prev_eval = _eval(
        custom_eval_config,
        prev_span,
        0.8,
        target_type=EvalTargetType.TRACE,
    )
    prev_member = ErrorClusterTraces.objects.create(
        cluster=trace_eval_issue,
        trace_id=prev_trace.id,
        eval_logger=prev_eval,
    )
    ErrorClusterTraces.objects.filter(pk=prev_member.pk).update(
        created_at=now - timedelta(days=10)
    )

    trends = feed._fetch_score_trends(
        trace_eval_issue, 14, project_id=str(trace_eval_issue.project_id)
    )

    assert len(trends) == 1
    assert trends[0].current == pytest.approx(0.4)
    assert trends[0].prev == pytest.approx(0.8)


def test_score_trend_serializer_allows_null_halves():
    cur_only = ScoreTrendSerializer(
        feed.ScoreTrend(label="Faithfulness", current=0.4, prev=None, sparkline=[0.4])
    )
    assert cur_only.data == {
        "label": "Faithfulness",
        "current": 0.4,
        "prev": None,
        "sparkline": [0.4],
    }

    prev_only = ScoreTrendSerializer(
        feed.ScoreTrend(label="Faithfulness", current=None, prev=0.7, sparkline=[0.7])
    )
    assert prev_only.data == {
        "label": "Faithfulness",
        "current": None,
        "prev": 0.7,
        "sparkline": [0.7],
    }
