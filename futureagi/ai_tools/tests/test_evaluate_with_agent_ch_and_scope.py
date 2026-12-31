"""Tests for caller-scoped ClickHouse fallback in evaluate_with_agent and eval_orchestrator."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from ai_tools.tools.evaluations.evaluate_with_agent import _source_is_visible
from ee.agenthub.eval_orchestrator.orchestrator import EvalConfig, EvalOrchestrator
from ee.agenthub.eval_orchestrator.utils import build_input_summary
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace

pytestmark = pytest.mark.requires_ee


def _make_ch_span(
    span_id: str,
    trace_id: str,
    project_id: str,
    *,
    name: str = "llm_call",
    input_text: str = "hello from ch",
    output_text: str = "answer from ch",
    session_id: str | None = None,
):
    return SimpleNamespace(
        id=span_id,
        pk=span_id,
        trace_id=trace_id,
        project_id=project_id,
        name=name,
        trace_name="ch-trace",
        observation_type="llm",
        status="ok",
        model="gpt-4o-mini",
        input=input_text,
        output=output_text,
        metadata="{}",
        parent_span_id=None,
        start_time=datetime(2026, 12, 14, 9, 0, tzinfo=UTC),
        created_at=datetime(2026, 12, 14, 9, 0, tzinfo=UTC),
        latency_ms=120,
        trace_session_id=session_id,
    )


class _FakeCHReader:
    def __init__(self, spans):
        self._spans = list(spans)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def newest_span_projects(self, span_ids, project_ids):
        allowed = {str(p) for p in project_ids}
        wanted = {str(s) for s in span_ids}
        return {
            str(s.id): str(s.project_id)
            for s in self._spans
            if str(s.id) in wanted and str(s.project_id) in allowed
        }

    def get(self, span_id, *, project_id=None, project_ids=None):
        allowed = (
            {str(project_id)} if project_id else {str(p) for p in (project_ids or [])}
        )
        for s in self._spans:
            if str(s.id) == str(span_id) and str(s.project_id) in allowed:
                return s
        return None

    def newest_trace_project(self, trace_id, project_ids):
        allowed = {str(p) for p in project_ids}
        for s in self._spans:
            if str(s.trace_id) == str(trace_id) and str(s.project_id) in allowed:
                return str(s.project_id)
        return None

    def get_trace_row(self, trace_id, *, project_id):
        for s in self._spans:
            if str(s.trace_id) == str(trace_id) and str(s.project_id) == str(
                project_id
            ):
                return {
                    "id": str(trace_id),
                    "name": s.trace_name,
                    "input": s.input,
                    "output": s.output,
                }
        return None

    def list_by_trace(self, trace_id, *, project_id=None, project_ids=None):
        allowed = (
            {str(project_id)} if project_id else {str(p) for p in (project_ids or [])}
        )
        return [
            s
            for s in self._spans
            if str(s.trace_id) == str(trace_id) and str(s.project_id) in allowed
        ]

    def list_by_session(self, session_id, *, project_id=None, project_ids=None):
        allowed = (
            {str(project_id)} if project_id else {str(p) for p in (project_ids or [])}
        )
        return [
            s
            for s in self._spans
            if str(s.trace_session_id) == str(session_id)
            and str(s.project_id) in allowed
        ]


@pytest.mark.django_db
class TestEvaluateWithAgentClickHouseAndScope:
    def _setup_orgs(self):
        org_a = Organization.objects.create(name="Org A")
        org_b = Organization.objects.create(name="Org B")
        ws_a = Workspace.objects.create(
            name="WS A", organization=org_a, is_default=True
        )
        ws_b = Workspace.objects.create(
            name="WS B", organization=org_b, is_default=True
        )
        user_a = User.objects.create(
            email=f"a-{uuid.uuid4().hex[:8]}@example.com",
            organization=org_a,
        )
        user_b = User.objects.create(
            email=f"b-{uuid.uuid4().hex[:8]}@example.com",
            organization=org_b,
        )
        proj_a = Project.no_workspace_objects.create(
            name=f"proj-a-{uuid.uuid4().hex[:6]}",
            organization=org_a,
            workspace=ws_a,
            model_type=Project._meta.get_field("model_type").choices[0][0],
            trace_type=Project._meta.get_field("trace_type").choices[0][0],
        )
        proj_b = Project.no_workspace_objects.create(
            name=f"proj-b-{uuid.uuid4().hex[:6]}",
            organization=org_b,
            workspace=ws_b,
            model_type=Project._meta.get_field("model_type").choices[0][0],
            trace_type=Project._meta.get_field("trace_type").choices[0][0],
        )
        ctx_a = ToolContext(user=user_a, organization=org_a, workspace=ws_a)
        ctx_b = ToolContext(user=user_b, organization=org_b, workspace=ws_b)
        return org_a, org_b, ws_a, ws_b, proj_a, proj_b, ctx_a, ctx_b

    def test_clickhouse_only_span_and_trace_visible_only_to_owning_org(self):
        org_a, org_b, ws_a, ws_b, proj_a, proj_b, ctx_a, ctx_b = self._setup_orgs()
        ch_span = _make_ch_span(
            "52f9f7958b644085",
            "trace-ch-001",
            str(proj_a.id),
            session_id="sess-ch-001",
        )
        reader = _FakeCHReader([ch_span])

        with patch(
            "tracer.services.trajectdb.span_reader.get_reader", return_value=reader
        ):
            assert _source_is_visible("span", "52f9f7958b644085", ctx_a) is True
            assert _source_is_visible("trace", "trace-ch-001", ctx_a) is True
            assert _source_is_visible("session", "sess-ch-001", ctx_a) is True

            assert _source_is_visible("span", "52f9f7958b644085", ctx_b) is False
            assert _source_is_visible("trace", "trace-ch-001", ctx_b) is False
            assert _source_is_visible("session", "sess-ch-001", ctx_b) is False

    def test_build_input_summary_enforces_org_scope_and_reads_clickhouse(self):
        org_a, org_b, ws_a, ws_b, proj_a, proj_b, ctx_a, ctx_b = self._setup_orgs()
        ch_span = _make_ch_span(
            "52f9f7958b644085",
            "trace-ch-002",
            str(proj_a.id),
            input_text="secret-org-a-input",
            output_text="secret-org-a-output",
            session_id="sess-ch-002",
        )
        reader = _FakeCHReader([ch_span])

        # Also create a PG span in org A to verify cross-org PG refusal
        pg_trace = Trace.no_workspace_objects.create(
            project=proj_a, name="pg-trace-a", input="pg-secret-a", output="pg-out-a"
        )
        pg_span = ObservationSpan.no_workspace_objects.create(
            project=proj_a,
            trace=pg_trace,
            name="pg-span-a",
            input="pg-secret-a",
            output="pg-out-a",
        )

        with patch(
            "tracer.services.trajectdb.span_reader.get_reader", return_value=reader
        ):
            # Owner reads ClickHouse-only span/trace/session
            span_summary = build_input_summary(
                "span",
                "52f9f7958b644085",
                organization_id=str(org_a.id),
                workspace=ws_a,
            )
            assert "secret-org-a-input" in span_summary

            trace_summary = build_input_summary(
                "trace",
                "trace-ch-002",
                organization_id=str(org_a.id),
                workspace=ws_a,
            )
            assert "llm_call" in trace_summary

            # Other org cannot read either CH or PG span
            other_ch = build_input_summary(
                "span",
                "52f9f7958b644085",
                organization_id=str(org_b.id),
                workspace=ws_b,
            )
            assert "secret-org-a-input" not in other_ch
            assert "Summary unavailable" in other_ch

            other_pg = build_input_summary(
                "span",
                str(pg_span.id),
                organization_id=str(org_b.id),
                workspace=ws_b,
            )
            assert "pg-secret-a" not in other_pg
            assert "Summary unavailable" in other_pg

    def test_orchestrator_inspect_and_preload_media_enforce_scope_and_use_clickhouse(
        self,
    ):
        org_a, org_b, ws_a, ws_b, proj_a, proj_b, ctx_a, ctx_b = self._setup_orgs()
        ch_span = _make_ch_span(
            "52f9f7958b644085",
            "trace-ch-003",
            str(proj_a.id),
            input_text="https://cdn.example.com/images/sample.png",
            output_text="done",
            session_id="sess-ch-003",
        )
        reader = _FakeCHReader([ch_span])

        pg_trace = Trace.no_workspace_objects.create(
            project=proj_a,
            name="pg-trace-media",
            input="https://cdn.example.com/images/org-a-only.png",
            output="ok",
        )
        pg_span = ObservationSpan.no_workspace_objects.create(
            project=proj_a,
            trace=pg_trace,
            name="pg-span-media",
            input="https://cdn.example.com/images/org-a-only.png",
            output="ok",
        )

        with (
            patch(
                "tracer.services.trajectdb.span_reader.get_reader", return_value=reader
            ),
            patch("ee.agenthub.eval_orchestrator.orchestrator.TuringClient"),
            patch("ee.agenthub.eval_orchestrator.orchestrator.LLM"),
        ):
            brief = {
                "strategy": "direct",
                "evaluation_plan": "check",
                "available_resources": {},
            }
            orch_a = EvalOrchestrator(
                EvalConfig(
                    criteria="check",
                    input_scope="span",
                    source_id="52f9f7958b644085",
                    organization_id=str(org_a.id),
                    workspace=ws_a,
                ),
                brief,
            )
            assert any(
                m["url"] == "https://cdn.example.com/images/sample.png"
                for m in orch_a._detected_media
            )
            detail = orch_a._inspect_span("52f9f7958b644085", "detail")
            assert detail["span_id"] == "52f9f7958b644085"
            trace_detail = orch_a._inspect_trace("trace-ch-003", "detail")
            assert trace_detail["trace_id"] == "trace-ch-003"
            assert len(trace_detail["spans"]) == 1

            # Org B must not preload media from Org A PG span or inspect Org A CH span
            orch_b = EvalOrchestrator(
                EvalConfig(
                    criteria="check",
                    input_scope="span",
                    source_id=str(pg_span.id),
                    organization_id=str(org_b.id),
                    workspace=ws_b,
                ),
                brief,
            )
            assert orch_b._detected_media == []
            with pytest.raises(ObservationSpan.DoesNotExist):
                orch_b._inspect_span("52f9f7958b644085", "detail")

    def test_missing_organization_id_fails_closed_for_pg_and_ch(self):
        org_a, _, ws_a, _, proj_a, _, _, _ = self._setup_orgs()
        pg_trace = Trace.no_workspace_objects.create(
            project=proj_a,
            name="pg-trace-unscoped",
            input="https://cdn.example.com/images/private.png",
            output="private-output",
        )
        pg_span = ObservationSpan.no_workspace_objects.create(
            project=proj_a,
            trace=pg_trace,
            name="pg-span-unscoped",
            input="https://cdn.example.com/images/private.png",
            output="private-output",
        )
        ch_span = _make_ch_span(
            "52f9f7958b644085",
            "trace-ch-unscoped",
            str(proj_a.id),
            input_text="private-ch-input",
        )
        reader = _FakeCHReader([ch_span])

        with (
            patch(
                "tracer.services.trajectdb.span_reader.get_reader", return_value=reader
            ),
            patch("ee.agenthub.eval_orchestrator.orchestrator.TuringClient"),
            patch("ee.agenthub.eval_orchestrator.orchestrator.LLM"),
        ):
            pg_summary = build_input_summary(
                "span", str(pg_span.id), organization_id=None
            )
            assert "private.png" not in pg_summary
            assert "Summary unavailable" in pg_summary

            ch_summary = build_input_summary(
                "span", "52f9f7958b644085", organization_id=None
            )
            assert "private-ch-input" not in ch_summary
            assert "Summary unavailable" in ch_summary

            brief = {
                "strategy": "direct",
                "evaluation_plan": "check",
                "available_resources": {},
            }
            orch = EvalOrchestrator(
                EvalConfig(
                    criteria="check",
                    input_scope="span",
                    source_id="52f9f7958b644085",
                    organization_id="",
                    workspace=None,
                ),
                brief,
            )
            assert orch._detected_media == []
            with pytest.raises(ObservationSpan.DoesNotExist):
                orch._inspect_span(str(pg_span.id), "detail")
            with pytest.raises(ObservationSpan.DoesNotExist):
                orch._inspect_span("52f9f7958b644085", "detail")
