"""``GET /tracer/trace/`` lists only the traces ``GET /tracer/trace/<id>/`` opens.

The detail reads ClickHouse: a trace with no live span there is not found. A
Postgres trace row whose spans never reached ClickHouse must not be listed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from rest_framework import status

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tests._ch_seed import seed_ch_spans

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


def _project(organization, workspace) -> Project:
    return Project.objects.create(
        name=f"agree-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _trace(project, name: str, *, in_clickhouse: bool) -> Trace:
    trace = Trace.objects.create(project=project, name=name)
    now = datetime.now(UTC)
    span = ObservationSpan.objects.create(
        id=f"sp-{uuid.uuid4().hex[:12]}",
        project=project,
        trace=trace,
        name=name,
        observation_type="llm",
        start_time=now - timedelta(seconds=2),
        end_time=now,
    )
    if in_clickhouse:
        seed_ch_spans([span])
    return trace


def _get(client, organization, workspace, path, params):
    return client.get(
        path,
        params,
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def _listed_ids(client, organization, workspace, project) -> set[str]:
    response = _get(
        client,
        organization,
        workspace,
        "/tracer/trace/",
        {"project_id": str(project.id), "limit": 50},
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    return {row["id"] for row in body.get("result", body)["results"]}


@pytest.mark.parametrize("route", ["clickhouse", "pg"])
def test_list_and_detail_agree(auth_client, organization, workspace, settings, route):
    # Every trace read is ClickHouse-only; the retired route toggle changes nothing.
    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_ROUTE_TRACE_LIST": route}
    project = _project(organization, workspace)
    stored = _trace(project, "stored", in_clickhouse=True)
    missing = _trace(project, "missing", in_clickhouse=False)

    listed = _listed_ids(auth_client, organization, workspace, project)

    assert listed == {str(stored.id)}
    for trace, expected in (
        (stored, status.HTTP_200_OK),
        (missing, status.HTTP_404_NOT_FOUND),
    ):
        detail = _get(
            auth_client,
            organization,
            workspace,
            f"/tracer/trace/{trace.id}/",
            {"project_id": str(project.id)},
        )
        assert detail.status_code == expected, detail.content


def test_list_is_unavailable_when_clickhouse_check_fails(
    auth_client, organization, workspace, monkeypatch
):
    from tracer.services.clickhouse.v2 import trace_root_reads
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailReadUnavailable,
    )

    def _fail(**_kwargs):
        raise TraceDetailReadUnavailable("clickhouse_query_failed")

    monkeypatch.setattr(trace_root_reads, "read_live_trace_keys", _fail)
    project = _project(organization, workspace)
    _trace(project, "stored", in_clickhouse=True)

    response = _get(
        auth_client,
        organization,
        workspace,
        "/tracer/trace/",
        {"project_id": str(project.id)},
    )

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
