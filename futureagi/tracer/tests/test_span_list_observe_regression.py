"""Regression tests for list_spans_observe minimal payload and empty-packed subquery (OME-1808)."""

from __future__ import annotations

import json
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
        page_size=10,
    )
    monkeypatch.setattr(builder, "_latest_state_packed_columns", lambda _sql: ())
    sql = builder._latest_state_source_sql(
        "_latest_spans",
        scope_sql="project_id = %(project_id)s",
        consumer_sql="SELECT id FROM _latest_spans",
    )
    assert "SELECT" in sql
    assert "AS _latest_spans" in sql
    assert "_physical_winner" not in sql


@pytest.mark.integration
@pytest.mark.django_db
def test_list_spans_observe_with_minimal_payload_returns_200_and_rows(
    auth_client, organization, workspace, caplog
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
        project=project,
        name="minimal-payload-trace",
        external_id=f"tr-{uuid.uuid4().hex[:12]}",
    )
    span = ObservationSpan.no_workspace_objects.create(
        id=f"sp-{uuid.uuid4().hex[:12]}",
        project=project,
        trace=trace,
        org_id=organization.id,
        name="minimal-payload-span",
        observation_type="llm",
        start_time=now - timedelta(seconds=5),
        end_time=now,
    )
    seed_ch_span(span)

    with caplog.at_level(logging.ERROR):
        response = auth_client.post(
            "/tracer/observation-span/list_spans_observe/",
            {"project_id": str(project.id), "page_size": 10},
            format="json",
            HTTP_X_ORGANIZATION_ID=str(organization.id),
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

    assert response.status_code == 200, response.content
    body = response.json()
    result = body.get("result") or body
    rows = (
        result.get("table")
        or result.get("data")
        or result.get("rows")
        or result.get("spans")
        or []
    )
    assert len(rows) >= 1, body
    assert not any(
        "observe_span_list_request_failed" in rec.getMessage() for rec in caplog.records
    )


def _span_list_rows(auth_client, organization, workspace, project, **params):
    response = auth_client.post(
        "/tracer/observation-span/list_spans_observe/",
        {"project_id": str(project.id), "page_size": 25, **params},
        format="json",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return response


@pytest.mark.integration
@pytest.mark.django_db
def test_list_spans_observe_serves_only_requested_attribute_keys(
    auth_client, organization, workspace, record_property
):
    """Embedding vectors stay off list rows unless their column is requested."""
    from tracer.tests._ch_seed import seed_ch_spans

    project = Project.no_workspace_objects.create(
        name=f"Observe Spans Attr Keys {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    now = datetime.now(UTC)
    # A page of embedding spans: 60 vectors of 1536 floats plus a text key each.
    vector = [0.25] * 1536
    attributes = {
        **{f"embedding.embeddings.{i}.embedding.vector": vector for i in range(60)},
        "embedding.embeddings.0.embedding.text": "text-0",
    }
    trace = Trace.no_workspace_objects.create(
        project=project,
        name="embedding-trace",
        external_id=f"tr-{uuid.uuid4().hex[:12]}",
    )
    spans = [
        ObservationSpan.no_workspace_objects.create(
            id=f"sp-{uuid.uuid4().hex[:12]}",
            project=project,
            trace=trace,
            org_id=organization.id,
            name=f"embedding-span-{n}",
            observation_type="embedding",
            start_time=now - timedelta(seconds=5 + n),
            end_time=now,
            span_attributes=attributes,
        )
        for n in range(25)
    ]
    seed_ch_spans(spans)

    full = _span_list_rows(auth_client, organization, workspace, project)
    lean = _span_list_rows(
        auth_client, organization, workspace, project, attribute_keys="[]"
    )
    one = _span_list_rows(
        auth_client,
        organization,
        workspace,
        project,
        attribute_keys='["embedding.embeddings.0.embedding.text"]',
    )

    for response in (full, lean, one):
        assert response.status_code == 200, response.content
    full_rows = full.json()["result"]["table"]
    lean_rows = lean.json()["result"]["table"]
    one_rows = one.json()["result"]["table"]
    assert len(full_rows) == len(lean_rows) == len(one_rows) == 25

    full_bytes = len(full.content)
    lean_bytes = len(lean.content)
    record_property("span_list_bytes_full", full_bytes)
    record_property("span_list_bytes_lean", lean_bytes)

    # Omitted: the legacy row keeps every attribute.
    assert all("embedding.embeddings.59.embedding.vector" in row for row in full_rows)
    # []: no attribute key at all, and the page is a small fraction of the full one.
    assert not any(
        key.startswith("embedding.embeddings.") for row in lean_rows for key in row
    )
    assert lean_bytes < 64 * 1024
    assert lean_bytes * 50 < full_bytes
    assert set(lean_rows[0]) <= set(full_rows[0])
    # One requested key: exactly that attribute, with its value.
    for row in one_rows:
        attribute_keys = {key for key in row if key.startswith("embedding.embeddings.")}
        assert attribute_keys == {"embedding.embeddings.0.embedding.text"}
        assert row["embedding.embeddings.0.embedding.text"] == "text-0"


@pytest.mark.integration
@pytest.mark.django_db
def test_list_spans_observe_rejects_attribute_keys_over_budget(
    auth_client, organization, workspace
):
    project = Project.no_workspace_objects.create(
        name=f"Observe Spans Attr Budget {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    keys = [f"key.{i}" for i in range(101)]
    response = _span_list_rows(
        auth_client,
        organization,
        workspace,
        project,
        attribute_keys=json.dumps(keys),
    )
    assert response.status_code == 400, response.content
    body = response.json()
    assert body["code"] == "attribute_keys_over_budget"
    assert body["details"]["attribute_keys"] == [
        "Request at most 100 attribute keys (512 chars each)."
    ]
