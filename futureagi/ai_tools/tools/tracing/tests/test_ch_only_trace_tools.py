"""Regression tests for ClickHouse-only collector traces in Falcon trace tools."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ai_tools.base import ToolContext
from ai_tools.tools.tracing.explore_trace import ExploreTraceInput, ExploreTraceTool
from ai_tools.tools.tracing.read_trace_span import (
    ReadTraceSpanInput,
    ReadTraceSpanTool,
)
from ai_tools.tools.tracing.submit_trace_finding import (
    SubmitTraceFindingInput,
    SubmitTraceFindingTool,
)
from tracer.models.trace_error_analysis import TraceErrorAnalysis, TraceErrorDetail


def _fake_span(trace_id: uuid.UUID, project_id: uuid.UUID, span_id: str = "span-1"):
    return SimpleNamespace(
        id=span_id,
        name="llm_call",
        observation_type="LLM",
        status="ERROR",
        model="gpt-4o",
        latency_ms=150,
        total_tokens=42,
        parent_span_id=None,
        start_time=datetime(2026, 12, 1, tzinfo=UTC),
        project_id=project_id,
        trace_id=trace_id,
        input="user prompt",
        output="error output",
        metadata="{}",
        span_events="[]",
        attrs_string={},
        attrs_number={},
        attrs_bool={},
        attributes_extra={},
        resource_attrs={},
    )


def _fake_reader(
    trace_id: uuid.UUID,
    project_id: uuid.UUID,
    span_id: str = "span-1",
):
    span = _fake_span(trace_id, project_id, span_id=span_id)
    trace_str = str(trace_id)
    proj_str = str(project_id)

    def _root_ids(trace_ids, project_ids=None):
        allowed = set(project_ids or [])
        if trace_str in trace_ids and proj_str in allowed:
            return {trace_str: (span_id, proj_str)}
        return {}

    def _newest_project(tid, project_ids):
        return proj_str if tid == trace_str and proj_str in project_ids else None

    def _list_by_trace(tid, project_id=None, limit=None):
        if str(tid) == trace_str and str(project_id) == proj_str:
            return [span][:limit]
        return []

    def _get(sid, *, project_id, trace_id):
        asked = (sid, project_id, trace_id)
        return span if asked == (span_id, proj_str, trace_str) else None

    reader = MagicMock()
    store = reader.__enter__.return_value
    store.root_ids_by_trace_ids.side_effect = _root_ids
    store.newest_trace_project.side_effect = _newest_project
    store.list_by_trace.side_effect = _list_by_trace
    store.get.side_effect = _get
    return reader


@pytest.mark.django_db
def test_ch_only_trace_explore_read_and_submit_finding_succeeds_and_isolates_workspace():
    from accounts.models.organization import Organization
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from tfc.constants.levels import Level
    from tracer.models.project import Project

    org = Organization.objects.create(name="CH Trace Org")
    ws_a = Workspace.objects.create(organization=org, name="WS A", is_default=True)
    ws_b = Workspace.objects.create(organization=org, name="WS B", is_default=False)

    user = User.objects.create(
        email=f"member-{uuid.uuid4().hex[:8]}@example.com",
        organization=org,
        is_active=True,
    )
    org_mem = OrganizationMembership.objects.create(
        user=user,
        organization=org,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=ws_a,
        organization_membership=org_mem,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=ws_b,
        organization_membership=org_mem,
        level=Level.MEMBER,
        is_active=True,
    )

    project_a = Project.objects.create(
        name="Project A",
        organization=org,
        workspace=ws_a,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    project_b = Project.objects.create(
        name="Project B",
        organization=org,
        workspace=ws_b,
        model_type="GenerativeLLM",
        trace_type="observe",
    )

    # Collector trace IDs with NO PostgreSQL Trace row.
    trace_a = uuid.uuid4()
    trace_b = uuid.uuid4()

    ctx_a = ToolContext(user=user, organization=org, workspace=ws_a)
    reader_a = _fake_reader(trace_a, project_a.id, span_id="span-a-1")

    with (
        patch(
            "tracer.services.clickhouse.v2.get_reader",
            return_value=reader_a,
        ),
        patch(
            "ai_tools.tools.tracing.explore_trace._spans_content_as_served",
            return_value={
                id(
                    reader_a.__enter__.return_value.list_by_trace(
                        str(trace_a), project_id=str(project_a.id)
                    )[0]
                ): {
                    "input": "user prompt",
                    "output": "error output",
                    "metadata": {},
                    "events": [],
                }
            },
        ),
        patch(
            "ai_tools.tools.tracing.read_trace_span._span_content_as_served",
            return_value={
                "input": "user prompt",
                "output": "error output",
                "metadata": {},
                "span_events": [],
            },
        ),
        patch.object(ExploreTraceTool, "_run_chauffeur", return_value={}),
    ):
        explore_res = ExploreTraceTool().execute(
            ExploreTraceInput(trace_id=trace_a), ctx_a
        )
        assert not explore_res.is_error, explore_res.content
        assert explore_res.data["total_spans"] == 1

        read_res = ReadTraceSpanTool().execute(
            ReadTraceSpanInput(trace_id=trace_a, span_id="span-a-1", exact=True),
            ctx_a,
        )
        assert not read_res.is_error, read_res.content
        assert "error output" in read_res.content

        finding_res = SubmitTraceFindingTool().execute(
            SubmitTraceFindingInput(
                trace_id=trace_a,
                category="Tool Error",
                impact="HIGH",
                confidence=0.9,
                urgency_to_fix="IMMEDIATE",
                location_spans=["span-a-1"],
                evidence_snippets=["error output"],
                description="Collector trace finding",
                root_causes=["root"],
                recommendation="fix it",
                immediate_fix="patch",
                trace_impact="failed",
            ),
            ctx_a,
        )
        assert not finding_res.is_error, finding_res.content
        assert finding_res.data["error_id"] == "E001"

    analyses = list(
        TraceErrorAnalysis.objects.filter(trace_id=trace_a, project=project_a)
    )
    assert len(analyses) == 1
    details = list(TraceErrorDetail.objects.filter(analysis=analyses[0]))
    assert [d.error_id for d in details] == ["E001"]

    # Negative case: trace_b belongs to project_b (workspace B); caller in
    # workspace A must get NOT_FOUND across all three tools and write nothing.
    reader_b = _fake_reader(trace_b, project_b.id, span_id="span-b-1")
    with patch(
        "tracer.services.clickhouse.v2.get_reader",
        return_value=reader_b,
    ):
        explore_b = ExploreTraceTool().execute(
            ExploreTraceInput(trace_id=trace_b), ctx_a
        )
        assert explore_b.is_error and explore_b.error_code == "NOT_FOUND"

        read_b = ReadTraceSpanTool().execute(
            ReadTraceSpanInput(trace_id=trace_b, span_id="span-b-1", exact=True),
            ctx_a,
        )
        assert read_b.is_error and read_b.error_code == "NOT_FOUND"

        finding_b = SubmitTraceFindingTool().execute(
            SubmitTraceFindingInput(
                trace_id=trace_b,
                category="Tool Error",
                impact="HIGH",
                confidence=0.9,
                urgency_to_fix="IMMEDIATE",
                location_spans=["span-b-1"],
                evidence_snippets=["error output"],
                description="Cross-workspace attempt",
                root_causes=["root"],
                recommendation="fix it",
                immediate_fix="patch",
                trace_impact="failed",
            ),
            ctx_a,
        )
        assert finding_b.is_error and finding_b.error_code == "NOT_FOUND"

    assert not TraceErrorAnalysis.objects.filter(trace_id=trace_b).exists()
