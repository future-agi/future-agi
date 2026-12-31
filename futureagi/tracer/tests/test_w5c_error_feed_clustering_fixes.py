"""Fast regressions for the W5C error-feed and clustering hardening."""

from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest


def test_cluster_detail_resolves_project_and_followups_use_primary_key():
    from tracer.queries.error_analysis import TraceErrorAnalysisDB

    project_id = "00000000-0000-0000-0000-000000000001"
    organization_id = "00000000-0000-0000-0000-000000000002"
    cluster = SimpleNamespace(pk="pk-a", project_id=project_id)
    manager = MagicMock()
    query = manager.filter.return_value
    query.filter.return_value = query
    query.values_list.return_value = ["pk-a"]
    query.first.return_value = cluster
    traces = MagicMock()
    traces.filter.return_value = traces
    traces.exclude.return_value = traces
    traces.values.return_value = traces
    traces.annotate.return_value = traces
    traces.order_by.return_value = []
    projects = MagicMock()
    projects.filter.return_value.exists.return_value = True

    with patch("tracer.queries.error_analysis.TraceErrorGroup.objects", manager), patch(
        "tracer.queries.error_analysis.ErrorClusterTraces.objects", traces
    ), patch("tracer.queries.error_analysis.Project.objects", projects):
        db = TraceErrorAnalysisDB()
        assert db.get_cluster_detail_data(
            "shared", project_id=project_id, organization_id=organization_id
        ) is cluster
        db.get_cluster_trace_navigation("shared", cluster_pk="pk-a")

    manager.filter.assert_called_once_with(
        cluster_id="shared", target_type="error_feed", deleted=False
    )
    query.filter.assert_any_call(project_id=project_id)
    query.filter.assert_any_call(project__organization_id=organization_id)
    traces.filter.assert_called_once_with(cluster_id="pk-a")


def test_feed_enrichment_keeps_same_trace_id_project_qualified():
    from tracer.queries import feed

    reader = MagicMock()
    reader.distinct_end_users_by_trace_ids.side_effect = [
        {"same-trace": {"user-a"}},
        {"same-trace": {"user-b"}},
    ]
    reader.trace_session_ids_by_trace_ids.side_effect = [
        {"same-trace": "session-a"},
        {"same-trace": "session-b"},
    ]
    members = [
        ("same-trace", None, "cluster-a", "project-a"),
        ("same-trace", None, "cluster-b", "project-b"),
    ]
    context = MagicMock()
    context.__enter__.return_value = reader
    context.__exit__.return_value = False

    with patch.object(feed, "get_reader", return_value=context):
        assert feed._fetch_users_affected_batch(members) == {
            "cluster-a": 1,
            "cluster-b": 1,
        }
        assert feed._fetch_sessions_batch(members) == {
            "cluster-a": 1,
            "cluster-b": 1,
        }

    assert reader.distinct_end_users_by_trace_ids.call_args_list == [
        call(["same-trace"], ["project-a"]),
        call(["same-trace"], ["project-b"]),
    ]
    assert reader.trace_session_ids_by_trace_ids.call_args_list == [
        call(["same-trace"], ["project-a"]),
        call(["same-trace"], ["project-b"]),
    ]


def test_failed_cluster_operation_does_not_mark_embedding():
    from tracer.queries.error_clustering import ErrorClusteringDB

    db = ErrorClusteringDB()
    db.ensure_centroid_table = MagicMock()
    db.ensure_error_embeddings_table = MagicMock()
    db.get_unclustered_embeddings = MagicMock(
        return_value=[
            {"id": "embedding-a", "error_detail_pk": "detail-a", "vector": [1.0], "family": "f"}
        ]
    )
    db.get_existing_cluster_centroids = MagicMock(
        return_value={"f": [{"cluster_id": "cluster-a", "centroid": [1.0]}]}
    )
    db.add_to_existing_cluster = MagicMock(return_value=None)
    db.cluster_unmatched_errors = MagicMock(return_value=[])
    db.mark_embeddings_as_clustered = MagicMock()
    clusterer = SimpleNamespace(_euclidean_distance=lambda *_: 0.1)

    projects = MagicMock()
    projects.filter.return_value.values_list.return_value.first.return_value = "org-a"
    with patch("tracer.queries.error_clustering.ErrorEmbeddingClusterer", return_value=clusterer), patch(
        "tracer.queries.error_clustering.Project.objects", projects
    ):
        result = db.cluster_unclustered_errors("project-a")

    assert result["matched_to_existing"] == 0
    db.mark_embeddings_as_clustered.assert_not_called()
    db.cluster_unmatched_errors.assert_called_once()


def test_cluster_creation_scopes_details_to_project():
    from tracer.queries.error_clustering import ErrorClusteringDB

    details = MagicMock()
    details.__iter__.return_value = iter([])
    manager = MagicMock()
    manager.filter.return_value.select_related.return_value = []
    with patch("tracer.queries.error_clustering.TraceErrorDetail.objects", manager):
        assert (
            ErrorClusteringDB().create_new_cluster(
                "project-a", ["detail-a"], [[1.0]], "family", MagicMock()
            )
            is None
        )
    manager.filter.assert_called_once_with(
        id__in=["detail-a"], analysis__project_id="project-a"
    )


def test_error_feed_storage_failure_is_typed_unavailable():
    from tracer.queries.error_analysis import ErrorFeedUnavailable, TraceErrorAnalysisDB

    groups = MagicMock()
    groups.filter.return_value.count.return_value = 0
    with patch("tracer.queries.error_analysis.TraceErrorGroup.objects", groups), patch(
        "tracer.queries.error_analysis.SQL_query_handler.get_error_clusters_for_feed",
        side_effect=RuntimeError("database offline"),
    ):
        with pytest.raises(ErrorFeedUnavailable):
            TraceErrorAnalysisDB().get_clusters_for_feed(project_ids=["project-a"])
