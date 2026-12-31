"""Tenant-reauthorization guards for asynchronous exact Observe reads."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist

from tracer.tests._tdb_seed import seed_spans


@pytest.mark.unit
@pytest.mark.django_db
def test_exact_observe_worker_reauthorizes_project_before_the_read(
    observe_project,
    organization,
    workspace,
):
    from tracer.services.trajectdb import query_service
    from tracer.tasks import exact_aggregation

    identity = {
        "project_id": str(observe_project.id),
        "organization_id": str(organization.id),
        "workspace_id": str(workspace.id),
        "filters": [],
    }
    reader = MagicMock(
        return_value={
            "nodes": [],
            "edges": [],
            "path_edges": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }
    )
    with patch(
        "tracer.services.trajectdb.exact_graph_reads.read_exact_agent_graph",
        reader,
    ):
        with patch.object(
            query_service,
            "TrajectDbQueryService",
            return_value=object(),
        ):
            exact_aggregation._observe_payload("observe-agent-graph", identity)
    reader.assert_called_once()

    observe_project.deleted = True
    observe_project.save(update_fields=["deleted"])
    reader.reset_mock()
    with pytest.raises(ValueError, match="project scope is unavailable"):
        exact_aggregation._observe_payload("observe-agent-graph", identity)
    reader.assert_not_called()


@pytest.mark.unit
@pytest.mark.django_db
@pytest.mark.parametrize("scope_failure", ["missing_org", "foreign_workspace"])
def test_exact_observe_worker_rejects_invalid_scope_before_clickhouse(
    observe_project,
    organization,
    workspace,
    scope_failure,
):
    from tracer.tasks import exact_aggregation

    identity = {
        "project_id": str(observe_project.id),
        "organization_id": str(organization.id),
        "workspace_id": str(workspace.id),
        "filters": [],
    }
    if scope_failure == "missing_org":
        identity.pop("organization_id")
    else:
        identity["workspace_id"] = str(uuid4())

    reader = MagicMock()
    with patch(
        "tracer.services.trajectdb.exact_graph_reads.read_exact_agent_graph",
        reader,
    ):
        with pytest.raises((ValueError, ObjectDoesNotExist)):
            exact_aggregation._observe_payload("observe-agent-graph", identity)
    reader.assert_not_called()


@pytest.mark.integration
def test_the_agent_graph_is_read_at_once_in_the_given_project_only():
    """No job is queued, so nothing has to authorize the project again: the
    request that was authorized reads it."""
    from tracer.services.trajectdb import graph_dispatch

    cache.clear()
    mine, theirs, trace = str(uuid4()), str(uuid4()), str(uuid4())
    at = datetime.now(UTC) - timedelta(hours=1)
    seed_spans(
        {
            "id": f"{name}-{owner[:8]}",
            "project_id": owner,
            "trace_id": trace,
            "parent_span_id": parent and f"{parent}-{owner[:8]}",
            "name": f"{name} {label}",
            "observation_type": kind,
            "start_time": at,
            "end_time": at + timedelta(seconds=1),
        }
        for owner, label in ((mine, "mine"), (theirs, "theirs"))
        for name, kind, parent in (("root", "agent", None), ("search", "tool", "root"))
    )
    with patch(
        "tracer.tasks.exact_aggregation.refresh_exact_aggregation_snapshot.apply_async"
    ) as enqueue:
        graph = graph_dispatch.fetch_agent_graph_ch(
            project_id=mine,
            filters=[],
            organization_id=str(uuid4()),
            workspace_id=str(uuid4()),
        )

    enqueue.assert_not_called()
    assert graph["query_complete"] is True
    assert {node["name"] for node in graph["nodes"]} == {"root mine", "search mine"}
