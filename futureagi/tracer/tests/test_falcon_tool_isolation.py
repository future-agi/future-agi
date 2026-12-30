"""Refusal, untouched rows and pinned foreground behavior."""

import uuid
from unittest.mock import Mock

import pytest

from ai_tools.base import ToolContext
from tracer.models.trace_error_analysis import TraceErrorAnalysis, TraceErrorDetail
from tracer.tests._falcon_analysis import (
    finding_params,
)
from tracer.tests._falcon_hold import (
    assert_activity_refused,
    assert_tool_refused,
)

pytestmark = pytest.mark.requires_ee


@pytest.fixture(params=["organization", "workspace", "project"])
def other_project(request, project):
    from accounts.models.organization import Organization
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from tracer.models.project import Project

    org = project.organization
    workspace = project.workspace
    if request.param == "organization":
        org = Organization.objects.create(name="Other organization")
    if request.param != "project":
        user = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex}@example.invalid", organization=org
        )
        workspace = Workspace.objects.create(
            name="Other workspace", organization=org, created_by=user
        )
    return Project.objects.create(
        name="Other project",
        organization=org,
        workspace=workspace,
        model_type=project.model_type,
        trace_type=project.trace_type,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "tool_name", ["read_trace_span", "explore_trace_legacy", "submit_trace_finding"]
)
def test_foreground_trace_tools_require_dev_pg_trace(
    project, other_project, monkeypatch, tool_name
):
    from ai_tools.registry import registry

    trace_id = str(uuid.uuid4())  # Analysis rows do not create a PG Trace.
    foreign = TraceErrorAnalysis.objects.create(
        trace_id=trace_id, project=other_project
    )
    before = TraceErrorAnalysis.objects.filter(pk=foreign.pk).values().get()
    ctx = ToolContext(
        project.workspace.created_by, project.organization, project.workspace
    )
    reader = Mock()
    reader.__enter__ = Mock(return_value=reader)
    reader.__exit__ = Mock(return_value=False)
    reader.root_ids_by_trace_ids.return_value = {}
    reader.list_by_trace.side_effect = AssertionError(
        "Read spans for a trace not in the caller's workspace"
    )
    monkeypatch.setattr(
        "tracer.services.trajectdb.span_reader.get_reader", Mock(return_value=reader)
    )
    params = {"trace_id": trace_id}
    if tool_name == "read_trace_span":
        params["span_id"] = "shared-span"
    elif tool_name == "submit_trace_finding":
        params = finding_params(trace_id) | {"analysis_id": str(foreign.pk)}
    result = registry.get(tool_name).run(params, ctx)
    assert result.is_error and result.error_code == "NOT_FOUND"
    assert TraceErrorAnalysis.objects.filter(pk=foreign.pk).values().get() == before
    assert not TraceErrorDetail.objects.filter(analysis=foreign).exists()
    reader.list_by_trace.assert_not_called()


def test_dev_claim_and_completed_row_precedence():
    from django.core.cache import cache

    from tracer.queries import deep_analysis_state as state

    pid = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    try:
        assert state.set_running(tid, project_id=pid)
        assert cache.get(f"deep_analysis:running:{pid}:{tid}") == "1"
        assert not state.set_running(tid, project_id=pid)
        assert state.status(tid, project_id=pid, has_analysis=False) == "running"
        state.set_failed(tid, project_id=pid)
        assert cache.get(f"deep_analysis:failed:{pid}:{tid}") == "1"
        assert state.status(tid, project_id=pid, has_analysis=False) == "failed"
        assert state.status(tid, project_id=pid, has_analysis=True) == "done"
        assert state.set_running(tid, project_id=pid)
        assert cache.get(f"deep_analysis:failed:{pid}:{tid}") is None
    finally:
        state.clear(tid, project_id=pid)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "missing_scope", ["organization", "workspace", "foreign_project"]
)
def test_foreground_span_uses_dev_trace_lookup(
    project, other_project, monkeypatch, missing_scope
):
    from ai_tools.registry import registry
    from ai_tools.tools.tracing._scope import project_scope_q
    from tracer.models.trace import Trace

    tid = uuid.uuid4()
    ctx = ToolContext(
        project.workspace.created_by, project.organization, project.workspace
    )
    if missing_scope == "foreign_project":
        ctx.project = other_project
    else:
        setattr(ctx, missing_scope, None)
    lookup = Mock(side_effect=Trace.DoesNotExist)
    monkeypatch.setattr(Trace.objects, "get", lookup)
    if missing_scope in ("workspace", "foreign_project"):
        reader_inst = Mock()
        reader_inst.__enter__ = Mock(return_value=reader_inst)
        reader_inst.__exit__ = Mock(return_value=False)
        reader_inst.root_ids_by_trace_ids.return_value = {}
        reader_inst.list_by_trace.side_effect = AssertionError(
            "Read spans for a missing trace"
        )
        reader = Mock(return_value=reader_inst)
    else:
        reader = Mock(side_effect=AssertionError("Reader used for a missing trace"))
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", reader)
    result = registry.get("read_trace_span").run(
        {"trace_id": str(tid), "span_id": "absent"}, ctx
    )
    assert result.is_error and result.error_code == "NOT_FOUND"
    # The lookup goes through the trace's project: organization and workspace.
    lookup.assert_called_once_with(project_scope_q(ctx), id=tid)
    if missing_scope in ("workspace", "foreign_project"):
        reader_inst.list_by_trace.assert_not_called()
    else:
        reader.assert_not_called()


@pytest.fixture
def outside_workspace(project):
    from accounts.models.workspace import Workspace

    return Workspace.objects.create(
        name="Outside the active workspace",
        organization=project.organization,
        created_by=project.workspace.created_by,
        is_default=False,
    )


def assert_queued_pair_refused(project_id, pair):
    from django.core.cache import cache

    from tracer.queries import deep_analysis_state

    assigned, other, ctx, outside = pair
    assert_tool_refused(ctx, outside, project_id, [assigned, other])
    # Even an entirely claimed batch must not get an already_running success.
    assert_tool_refused(ctx, outside, project_id, [other])
    # A pre-hold Temporal message can contain a trace with a live claim.
    # Refusing that message must preserve even the claim for its own input.
    assert deep_analysis_state.is_running(other, project_id=project_id)
    assert_activity_refused(project_id, [assigned, other])
    assert cache.get(f"deep_analysis:running:{project_id}:{other}") == "1"
    assert deep_analysis_state.is_running(other, project_id=project_id)


