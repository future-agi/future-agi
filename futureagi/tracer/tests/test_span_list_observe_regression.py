"""Regression tests for list_spans_observe minimal payload and empty-packed subquery (OME-1808)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)


def test_latest_state_subquery_handles_empty_packed_columns(monkeypatch):
    builder = SpanListQueryBuilderV2(
        project_id=str(uuid.uuid4()),
        organization_id=str(uuid.uuid4()),
        page_size=10,
    )
    monkeypatch.setattr(builder, "_latest_state_packed_columns", lambda _sql: None)
    sql = builder._latest_state_subquery(
        scope_sql="project_id = %(project_id)s",
        consumer_sql="SELECT span_id FROM _latest_spans",
        alias="_latest_spans",
    )
    assert "SELECT" in sql
    assert "AS _latest_spans" in sql
    assert "_physical_winner" not in sql


@pytest.mark.integration
@pytest.mark.django_db
def test_list_spans_observe_with_minimal_payload_returns_200_and_rows(
    api_client, user, organization, workspace, caplog
):
    from tracer.tests._ch_seed import seed_ch_span

    project = Project.no_workspace_objects.create(
        name=f"Observe Spans Minimal {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    now = datetime.now(UTC)
    trace = Trace.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        trace_id=f"tr-{uuid.uuid4().hex[:12]}",
    )
    span = ObservationSpan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        trace=trace,
        span_id=f"sp-{uuid.uuid4().hex[:12]}",
        name="minimal-payload-span",
        observation_type="LLM",
        start_time=now - timedelta(seconds=5),
        end_time=now,
    )
    seed_ch_span(span)

    api_client.force_authenticate(user=user)
    with caplog.at_level(logging.ERROR):
        response = api_client.post(
            "/tracer/observation-span/list_spans_observe/",
            {"project_id": str(project.id), "page_size": 10},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(organization.id),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 200, response.content
    body = response.json()
    result = body.get("result") or body
    rows = result.get("data") or result.get("rows") or result.get("spans") or []
    assert len(rows) >= 1, body
    assert not any(
        "observe_span_list_request_failed" in rec.getMessage()
        for rec in caplog.records
    )
