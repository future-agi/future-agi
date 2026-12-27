"""Tests for lazy loading of Error Feed RCA investigation trail."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status

from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.models.trace_grouping import TraceGroupingIssueState, TraceGroupingScope
from tracer.queries.feed import get_cluster_detail, get_cluster_rca_trace
from tracer.tests.test_feed_recording_gate import (  # noqa: F401
    error_feed_licensed,
    make_issue,
    trace_store,
)


def _seed_trail(cluster: TraceErrorGroup) -> list[dict]:
    trail = [
        {
            "type": "reasoning",
            "text": "Checked failing turns quoting https://secret.example/audio.wav.",
        },
        {
            "type": "step_start",
            "call_id": "c1",
            "tool": "search_spans",
            "args": {"query": "audio"},
        },
        {
            "type": "step_result",
            "call_id": "c1",
            "tool": "search_spans",
            "result": {"hits": 3},
        },
        {
            "type": "synthesis",
            "synthesis": "The prompt omits the guard.",
            "fix": "Add the guard.",
            "confidence": "H",
            "suggested_questions": ["Q1", "Q2"],
        },
    ]
    cluster.rca_synthesis = "The prompt omits the guard."
    cluster.rca_fix = "Add the guard."
    cluster.rca_confidence = "H"
    cluster.rca_trace = trail
    cluster.save(
        update_fields=[
            "rca_synthesis",
            "rca_fix",
            "rca_confidence",
            "rca_trace",
            "updated_at",
        ]
    )
    return trail


def test_core_detail_defers_rca_trace_and_omits_it_from_payload(
    auth_client,
    make_issue,  # noqa: F811
    error_feed_licensed,  # noqa: F811
):
    cluster = make_issue("none")
    _seed_trail(cluster)

    with CaptureQueriesContext(connection) as queries:
        detail = get_cluster_detail(cluster.cluster_id, [str(cluster.project_id)])

    assert detail is not None
    assert detail.rca is not None
    assert detail.rca.synthesis == "The prompt omits the guard."
    assert detail.rca.trace is None
    cluster_selects = [
        q["sql"]
        for q in queries
        if TraceErrorGroup._meta.db_table in q["sql"].lower()
        and q["sql"].lstrip().upper().startswith("SELECT")
    ]
    assert cluster_selects
    assert all("rca_trace" not in sql for sql in cluster_selects)

    resp = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/")
    assert resp.status_code == status.HTTP_200_OK, resp.json()
    rca = resp.json()["result"]["rca"]
    assert rca["synthesis"] == "The prompt omits the guard."
    assert "trace" not in rca


def test_lazy_rca_trace_endpoint_returns_strict_trail_and_enforces_scope(
    auth_client,
    make_issue,  # noqa: F811
    error_feed_licensed,  # noqa: F811
):
    cluster = make_issue("none")
    _seed_trail(cluster)

    resp = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/rca-trace/")
    assert resp.status_code == status.HTTP_200_OK, resp.json()
    trace = resp.json()["result"]["trace"]
    assert [f["type"] for f in trace] == [
        "reasoning",
        "step_start",
        "step_result",
        "synthesis",
    ]
    assert "://" not in trace[0]["text"]
    assert trace[-1]["suggested_questions"] == ["Q1", "Q2"]

    # Missing cluster returns 404.
    missing = auth_client.get("/tracer/feed/issues/DOES-NOT-EXIST/rca-trace/")
    assert missing.status_code == status.HTTP_404_NOT_FOUND

    # Out-of-scope project_ids returns None at query layer.
    assert (
        get_cluster_rca_trace(
            cluster.cluster_id, ["00000000-0000-0000-0000-000000000000"]
        )
        is None
    )

    # Retired cluster is hidden.
    scope, _ = TraceGroupingScope.no_workspace_objects.get_or_create(
        project=cluster.project,
        defaults={
            "organization_id": cluster.project.organization_id,
            "workspace_id": cluster.project.workspace_id,
        },
    )
    TraceGroupingIssueState.no_workspace_objects.update_or_create(
        cluster=cluster, defaults={"scope": scope, "retired": True}
    )
    retired = auth_client.get(f"/tracer/feed/issues/{cluster.cluster_id}/rca-trace/")
    assert retired.status_code == status.HTTP_404_NOT_FOUND
