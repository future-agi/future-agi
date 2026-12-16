"""ADD110 step 3a: clustering and feed quality readers exclude late spans.

A span tagged ``fi.trial.after_deadline`` is not assessed: its eval is left out
of every score and counted in ``not_assessed_count``; a non-late scored eval
still scores. Real Postgres rows; no stored result is changed.
"""

import uuid

import pytest
from django.utils import timezone

from tracer.models.observation_span import (
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.trace import Trace
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.queries import eval_clustering, feed
from tracer.services import eval_quality

pytestmark = pytest.mark.django_db

LATE = {"fi.trial.after_deadline": True}
LATE_REASON = "fi.trial.after_deadline"


def _trace(project):
    return Trace.objects.create(project=project, name="step3a trace")


def _span(project, trace, attrs=None):
    now = timezone.now()
    return ObservationSpan.objects.create(
        id=f"s3a_{uuid.uuid4().hex[:12]}",
        project=project,
        trace=trace,
        name="step3a span",
        observation_type="llm",
        start_time=now,
        end_time=now,
        span_attributes=attrs or {},
    )


def _eval(config, trace, span, score, **kw):
    return EvalLogger.objects.create(
        trace=trace,
        observation_span=span,
        custom_eval_config=config,
        output_float=score,
        **kw,
    )


@pytest.fixture
def world(project, custom_eval_config):
    """One trace with a late span (score 0.0) and a normal span (score 0.9)."""
    trace = _trace(project)
    late = _span(project, trace, LATE)
    ok = _span(project, trace)
    late_eval = _eval(custom_eval_config, trace, late, 0.0)
    ok_eval = _eval(custom_eval_config, trace, ok, 0.9)
    return trace, late_eval, ok_eval


@pytest.fixture
def late_only(project, custom_eval_config):
    trace = _trace(project)
    late = _span(project, trace, LATE)
    return trace, _eval(custom_eval_config, trace, late, 0.0)


def test_projection_module_is_imported_by_both_readers():
    assert eval_quality is not None
    for module in (eval_clustering, feed):
        assert hasattr(module, "eval_quality") or hasattr(module, "pg_scored_q")


def test_cluster_impact_ignores_late_eval(project, world):
    trace, late_eval, ok_eval = world
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="S3A-1",
        error_type="x",
        issue_group="g",
        title="t",
        source=ClusterSource.EVAL,
    )
    for ev in (late_eval, ok_eval):
        ErrorClusterTraces.objects.create(cluster=cluster, trace=trace, eval_logger=ev)
    # Only the 0.9 eval scores: LOW impact, not the 0.45 average (MEDIUM).
    assert eval_clustering._compute_cluster_impact(cluster) == "LOW"


def test_cluster_impact_late_only_is_no_data_not_zero(project, late_only):
    trace, late_eval = late_only
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="S3A-2",
        error_type="x",
        issue_group="g",
        title="t",
        source=ClusterSource.EVAL,
    )
    ErrorClusterTraces.objects.create(
        cluster=cluster, trace=trace, eval_logger=late_eval
    )
    # A silent 0.0 would be HIGH; no scored eval is the no-data MEDIUM.
    assert eval_clustering._compute_cluster_impact(cluster) == "MEDIUM"


def test_get_trace_score_ignores_late_eval(world):
    trace, _, _ = world
    assert feed._get_trace_score(str(trace.id)) == pytest.approx(0.9)


def test_get_trace_score_late_only_is_none(late_only):
    trace, _ = late_only
    assert feed._get_trace_score(str(trace.id)) is None


def test_get_trace_scores_batch_ignores_late_eval(project, world):
    trace, _, _ = world
    out = feed._get_trace_scores_batch([str(trace.id)], str(project.id))
    assert out == {str(trace.id): pytest.approx(0.9)}


def test_get_trace_scores_batch_late_only_has_no_entry(project, late_only):
    trace, _ = late_only
    assert feed._get_trace_scores_batch([str(trace.id)], str(project.id)) == {}


def test_avg_eval_score_ignores_late_eval(project, world):
    trace, _, _ = world
    assert feed._avg_eval_score([str(trace.id)], str(project.id)) == pytest.approx(0.9)


def test_avg_eval_score_late_only_is_none(project, late_only):
    trace, _ = late_only
    assert feed._avg_eval_score([str(trace.id)], str(project.id)) is None


def _session_evals(project, config, late_score, ok_score):
    """Session-target rows carry no span (model constraint), so a late session
    eval is the persisted late-input skip row."""
    from tracer.models.trace_session import TraceSession

    session = TraceSession.objects.create(project=project, name="s3a session")
    for score, extra in (
        (late_score, {"status": "skipped", "skipped_reason": LATE_REASON}),
        (ok_score, {}),
    ):
        EvalLogger.objects.create(
            trace=None,
            trace_session=session,
            custom_eval_config=config,
            target_type=EvalTargetType.SESSION,
            output_float=score,
            **extra,
        )
    return session


def test_avg_session_eval_score_ignores_late_eval(project, custom_eval_config):
    session = _session_evals(project, custom_eval_config, 0.0, 0.8)
    assert feed._avg_session_eval_score([str(session.id)]) == pytest.approx(0.8)


def test_avg_session_eval_score_late_only_is_none(project, custom_eval_config):
    session = _session_evals(project, custom_eval_config, 0.0, None)
    assert feed._avg_session_eval_score([str(session.id)]) is None


def test_trace_judge_ignores_late_eval(project, world):
    trace, late_eval, ok_eval = world
    EvalLogger.objects.filter(pk=late_eval.pk).update(eval_explanation="late reason")
    EvalLogger.objects.filter(pk=ok_eval.pk).update(eval_explanation="ok reason")
    out = feed._trace_judges_batch([str(trace.id)], str(project.id))
    assert out == {str(trace.id): ("ok reason", pytest.approx(0.9))}


def test_session_judge_ignores_late_eval(project, custom_eval_config):
    session = _session_evals(project, custom_eval_config, 0.0, 0.8)
    EvalLogger.objects.filter(trace_session=session, output_float=0.0).update(
        eval_explanation="late reason"
    )
    EvalLogger.objects.filter(trace_session=session, output_float=0.8).update(
        eval_explanation="ok reason"
    )
    out = feed._session_judges_batch([str(session.id)])
    assert out == {str(session.id): ("ok reason", pytest.approx(0.8))}


def test_sidebar_evaluations_ignore_late_eval(project, world, custom_eval_config):
    trace, _, _ = world
    out = feed._fetch_sidebar_evaluations([str(trace.id)], str(project.id))
    assert [r.label for r in out] == [custom_eval_config.name]
    assert out[0].score == pytest.approx(0.9)


def test_sidebar_evaluations_late_only_is_not_a_zero(project, late_only):
    trace, _ = late_only
    assert feed._fetch_sidebar_evaluations([str(trace.id)], str(project.id)) == []


def test_score_trends_ignore_late_eval(project, world, monkeypatch):
    trace, _, _ = world
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="S3A-3",
        error_type="x",
        issue_group="g",
        title="t",
        source=ClusterSource.SCANNER,
    )
    monkeypatch.setattr(
        feed, "_member_ids_in_window", lambda *a, **k: ([str(trace.id)], [])
    )
    out = feed._fetch_score_trends(cluster, 14, project_id=str(project.id))
    assert [t.current for t in out] == [pytest.approx(0.9)]


def test_score_trends_late_only_is_empty(project, late_only, monkeypatch):
    trace, _ = late_only
    cluster = TraceErrorGroup.objects.create(
        project=project,
        cluster_id="S3A-4",
        error_type="x",
        issue_group="g",
        title="t",
        source=ClusterSource.SCANNER,
    )
    monkeypatch.setattr(
        feed, "_member_ids_in_window", lambda *a, **k: ([str(trace.id)], [])
    )
    assert feed._fetch_score_trends(cluster, 14, project_id=str(project.id)) == []


def test_not_assessed_count_reflects_late_eval(world):
    _, late_eval, ok_eval = world
    rows = [
        {
            "span_attributes": e.observation_span.span_attributes,
            "span_id": e.observation_span_id,
            "trace_id": str(e.trace_id),
            "eval_config_id": str(e.custom_eval_config_id),
        }
        for e in (late_eval, ok_eval)
    ]
    scored, omitted, count = eval_quality.split_rows(rows)
    assert (len(scored), len(omitted), count) == (1, 1, 1)
