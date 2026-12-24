"""Feed keeps its pinned cluster-access and completed-row contracts."""

import uuid
from unittest.mock import Mock

import pytest

from tracer.models.trace_error_analysis import (
    ErrorClusterTraces,
    TraceErrorAnalysis,
    TraceErrorDetail,
)
from tracer.queries import deep_analysis_state, feed
from tracer.tests.test_error_analysis import make_feed_group
from tracer.tests.test_falcon_tool_isolation import other_project as other_project


@pytest.mark.django_db
def test_inaccessible_cluster_still_denies_get_and_dispatch(project, other_project):
    trace_id = str(uuid.uuid4())
    cluster = make_feed_group(project, "shared-cluster")
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    own = TraceErrorAnalysis.objects.create(trace_id=trace_id, project=project)
    TraceErrorDetail.objects.create(
        analysis=own, error_id="E001", category="Test", recommendation="Own fix"
    )
    foreign = TraceErrorAnalysis.objects.create(
        trace_id=trace_id, project=other_project
    )
    TraceErrorDetail.objects.create(
        analysis=foreign,
        error_id="E001",
        category="Test",
        recommendation="Private foreign fix",
    )

    # Either project owns an analysis, but only `project` owns this cluster.
    outside = [str(other_project.pk)]
    assert feed.get_deep_analysis(cluster.cluster_id, trace_id, outside) is None
    assert feed.dispatch_deep_analysis(cluster.cluster_id, trace_id, outside) is None


@pytest.mark.django_db
@pytest.mark.parametrize("state", ["running", "failed"])
def test_stored_feed_result_wins_without_cache_reads(project, state, monkeypatch):
    trace_id = str(uuid.uuid4())
    cluster = make_feed_group(project, "background-state")
    ErrorClusterTraces.objects.create(cluster=cluster, trace_id=trace_id)
    TraceErrorAnalysis.objects.create(
        trace_id=trace_id, project=project, overall_score=2.0
    )
    pid = str(project.id)
    if state == "running":
        deep_analysis_state.set_running(trace_id, project_id=pid)
    else:
        deep_analysis_state.set_failed(trace_id, project_id=pid)
    cache_read = Mock(side_effect=ConnectionError("cache offline"))
    monkeypatch.setattr(
        deep_analysis_state,
        "cache",
        Mock(wraps=deep_analysis_state.cache, get=cache_read),
    )
    try:
        result = feed.get_deep_analysis(cluster.cluster_id, trace_id, [pid])
        assert result.status == "done"
        cache_read.assert_not_called()
        assert not result.recommendations
    finally:
        deep_analysis_state.clear(trace_id, project_id=pid)


@pytest.mark.django_db
def test_preupgrade_trace_only_marker_is_ignored(project, monkeypatch):
    from django.core.cache import cache

    tid = str(uuid.uuid4())
    pid = str(project.pk)
    group = make_feed_group(project, "preupgrade")
    ErrorClusterTraces.objects.create(cluster=group, trace_id=tid)
    args = (group.cluster_id, tid, [pid])
    old_key = f"deep_analysis:running:{tid}"
    cache.set(old_key, "1", 3600)
    enqueue = Mock()
    monkeypatch.setattr("tracer.tasks.run_deep_analysis_on_demand.delay", enqueue)
    try:
        assert feed.get_deep_analysis(*args).status == "idle"
        assert feed.dispatch_deep_analysis(*args).status == "running"
        enqueue.assert_called_once_with(tid, False, project_id=pid)
        assert feed.dispatch_deep_analysis(*args).status == "running"
        enqueue.assert_called_once_with(tid, False, project_id=pid)
        assert cache.get(old_key) == "1"
        assert deep_analysis_state.is_running(tid, project_id=pid)
    finally:
        cache.delete(old_key)
        deep_analysis_state.clear(tid, project_id=pid)


@pytest.mark.django_db
def test_deep_analysis_state_is_per_project(project, other_project, monkeypatch):
    tid = str(uuid.uuid4())
    pid_a, pid_b = str(project.pk), str(other_project.pk)
    group_a = make_feed_group(project, "state-a")
    group_b = make_feed_group(other_project, "state-b")
    ErrorClusterTraces.objects.create(cluster=group_a, trace_id=tid)
    ErrorClusterTraces.objects.create(cluster=group_b, trace_id=tid)
    args_a = (group_a.cluster_id, tid, [pid_a])
    args_b = (group_b.cluster_id, tid, [pid_b])
    enqueue = Mock()
    monkeypatch.setattr("tracer.tasks.run_deep_analysis_on_demand.delay", enqueue)
    try:
        assert feed.dispatch_deep_analysis(*args_a).status == "running"
        assert feed.get_deep_analysis(*args_a).status == "running"
        assert feed.get_deep_analysis(*args_b).status == "idle"
        assert feed.dispatch_deep_analysis(*args_b).status == "running"
        assert enqueue.call_count == 2
        assert enqueue.call_args_list[0].kwargs == {"project_id": pid_a}
        assert enqueue.call_args_list[1].kwargs == {"project_id": pid_b}

        deep_analysis_state.set_failed(tid, project_id=pid_a)
        assert feed.get_deep_analysis(*args_a).status == "failed"
        assert feed.get_deep_analysis(*args_b).status == "running"
    finally:
        deep_analysis_state.clear(tid, project_id=pid_a)
        deep_analysis_state.clear(tid, project_id=pid_b)
