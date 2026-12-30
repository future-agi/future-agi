"""The incremental centroid update must read the CURRENT centroid version.

``assign_to_cluster`` adds a row per member instead of updating one. TrajectDB
returns only the row with the highest ``_version`` of a cluster, so the write has
to put its row above the one it read: with a lower version the new mean is dropped
without an error, and since ``member_count`` is the weight in ``_update_centroid``
the error compounds into every later update rather than washing out.

DB-free: every Django and TrajectDB collaborator is mocked. The reads run against
a real server in ``test_clustering_grouping_live.py``.
"""

import time
from unittest.mock import MagicMock, patch

import pytest

from tracer.queries.scan_clustering import assign_to_cluster
from tracer.types.scan_types import ClusterableIssue

_CLUSTER = "S-1234ABCD"
_PROJECT = "3fa85f64-5717-4562-b3fc-2c963f66afa6"


def _issue() -> ClusterableIssue:
    return ClusterableIssue(
        issue_id="11111111-1111-1111-1111-111111111111",
        trace_id="22222222-2222-2222-2222-222222222222",
        project_id=_PROJECT,
        category="Tool-related",
        group="Tool Failures",
        fix_layer="Prompt",
        brief="answered without calling the tool",
        confidence="H",
    )


def _run(select_rows):
    """Drive assign_to_cluster with Django collaborators stubbed; return the client."""
    client = MagicMock()
    client.query.return_value.rows = select_rows
    with (
        patch(
            "tracer.queries.scan_clustering.get_trajectdb_client", return_value=client
        ),
        patch("tracer.queries.scan_clustering.ensure_centroid_table"),
        patch("tracer.queries.scan_clustering.TraceErrorGroup") as group,
        patch("tracer.queries.scan_clustering.TraceScanIssue"),
        patch("tracer.queries.scan_clustering.ErrorClusterTraces"),
        patch("tracer.queries.scan_clustering.is_grouping_issue", return_value=False),
        patch("tracer.services.feed_alerts.events.issue_snapshot"),
        patch("tracer.services.feed_alerts.events.record_issue_event"),
        patch("tracer.services.feed_escalation_publication.bind_scan_occurrence"),
    ):
        group.objects.get.return_value = MagicMock(error_count=0, total_events=0)
        assign_to_cluster(_CLUSTER, _PROJECT, _issue(), [1.0, 0.0, 0.0])
    return client


def _written(client):
    client.insert_rows.assert_called_once()
    table, (row,) = client.insert_rows.call_args.args
    assert table == "cluster_centroids"
    return row


def test_read_is_project_and_cluster_scoped():
    client = _run([([0.0, 1.0, 0.0], 4, 7)])
    sql, params = client.query.call_args.args
    assert "project_id = {project_id:String}" in sql
    assert "cluster_id = {cluster_id:String}" in sql
    assert params == {"project_id": _PROJECT, "cluster_id": _CLUSTER}


def test_running_mean_uses_the_returned_count_as_the_weight():
    # 4 existing members at [0,1,0], new member [1,0,0] -> (4*old + new)/5
    row = _written(_run([([0.0, 1.0, 0.0], 4, 7)]))
    assert row["member_count"] == 5
    assert row["centroid"] == pytest.approx([0.2, 0.8, 0.0])
    assert (row["project_id"], row["cluster_id"]) == (_PROJECT, _CLUSTER)
    assert (row["family"], row["is_deleted"]) == ("Tool-related", 0)


@pytest.mark.parametrize("ahead", [0, 60 * 10**9])
def test_the_new_row_is_versioned_above_the_one_it_replaces(ahead):
    """Also when a host with a faster clock wrote the stored one."""
    stored = time.time_ns() + ahead
    row = _written(_run([([0.0, 1.0, 0.0], 4, stored)]))
    assert row["_version"] > stored


def test_missing_centroid_seeds_from_the_issue_rather_than_an_empty_vector():
    row = _written(_run([]))
    assert row["member_count"] == 1
    assert row["centroid"] == [1.0, 0.0, 0.0]
