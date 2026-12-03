"""The tracing tools reach a trace only in the caller's workspace.

``Trace`` has no workspace of its own, so each tool resolves the trace through
its project with the rule the trace pages use. One organization holds two
workspaces: the default one and another. A caller in either workspace who asks
for a trace in the other gets exactly the answer an unknown trace id gets, and
the span store is not read; a trace in the caller's own workspace still works.

These run on the real database; the span store is a stub.
"""

import uuid
from dataclasses import replace
from unittest.mock import Mock

import pytest

from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from ai_tools.registry import registry
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_project, make_trace
from tracer.models.trace_error_analysis import TraceErrorAnalysis, TraceErrorDetail
from tracer.tests._falcon_analysis import finding_params, install_reader, score_params

TRACE_TOOLS = [
    "read_trace_span",
    "explore_trace_legacy",
    "submit_trace_finding",
    "submit_trace_scores",
]


@pytest.fixture
def other_workspace(tool_context):
    return Workspace.objects.create(
        name="Other Workspace",
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )


@pytest.fixture
def traces(tool_context, other_workspace):
    """One trace in the default workspace and one in the other workspace."""
    other_project = make_project(
        tool_context, name="Other Project", workspace=other_workspace
    )
    return {
        "default": make_trace(tool_context),
        "other": make_trace(tool_context, project=other_project),
    }


@pytest.fixture
def stub_followups(monkeypatch):
    """Keep scoring's follow-up work (state marker, embeddings, clustering)
    local to the test."""
    for path in (
        "tracer.queries.deep_analysis_state.clear",
        "tracer.queries.error_analysis.TraceErrorAnalysisDB"
        ".ingest_trace_error_embeddings",
        "tracer.tasks.error_analysis.cluster_project_errors.delay",
    ):
        monkeypatch.setattr(path, Mock())


@pytest.fixture
def stub_summary(monkeypatch):
    """The legacy explorer's model summary is outside this scope check."""
    from ai_tools.tools.tracing.explore_trace import ExploreTraceTool

    summary = Mock(return_value={"sub_flows": [], "trace_overview": ""})
    monkeypatch.setattr(ExploreTraceTool, "_run_chauffeur", summary)
    return summary


def _caller(tool_context, workspace):
    return ToolContext(
        user=tool_context.user,
        organization=tool_context.organization,
        workspace=workspace,
    )


def _params(tool_name, trace_id):
    if tool_name == "read_trace_span":
        return {"trace_id": trace_id, "span_id": "shared-span"}
    if tool_name == "submit_trace_finding":
        return finding_params(trace_id)
    if tool_name == "submit_trace_scores":
        return score_params(trace_id)
    return {"trace_id": trace_id}


def _call(tool_name, params, context, entry):
    """Through ``run`` (transport layers) or ``execute`` (native callers)."""
    if entry == "run":
        return run_tool(tool_name, params, context)
    tool = registry.get(tool_name)
    return tool.execute(tool.input_model(**params), context)


@pytest.mark.parametrize("entry", ["run", "execute"])
@pytest.mark.parametrize("caller_workspace", ["default", "other"])
@pytest.mark.parametrize("tool_name", TRACE_TOOLS)
def test_trace_in_another_workspace_answers_like_an_unknown_id(
    tool_context,
    other_workspace,
    traces,
    monkeypatch,
    tool_name,
    caller_workspace,
    entry,
):
    if caller_workspace == "other":
        caller = _caller(tool_context, other_workspace)
        target = traces["default"]
    else:
        caller = tool_context
        target = traces["other"]
    trace_id = str(target.id)
    # The span store does hold the trace, under its own project.
    reader = install_reader(monkeypatch, target.project, trace_id)
    unknown_id = str(uuid.uuid4())

    hidden = _call(tool_name, _params(tool_name, trace_id), caller, entry)
    unknown = _call(tool_name, _params(tool_name, unknown_id), caller, entry)

    assert hidden.is_error and hidden.error_code == "NOT_FOUND"
    expected = replace(unknown, content=unknown.content.replace(unknown_id, trace_id))
    assert hidden == expected
    reader.list_by_trace.assert_not_called()
    if tool_name != "submit_trace_scores":
        # Scores resolve the trace's project from the span store's root row;
        # every other tool refuses before touching the span store.
        assert reader.method_calls == []
    assert not TraceErrorAnalysis.objects.exists()
    assert not TraceErrorDetail.objects.exists()


@pytest.mark.parametrize("caller_workspace", ["default", "other"])
@pytest.mark.parametrize("tool_name", TRACE_TOOLS)
def test_trace_in_the_callers_workspace_still_works(
    tool_context,
    other_workspace,
    traces,
    monkeypatch,
    stub_followups,
    stub_summary,
    tool_name,
    caller_workspace,
):
    if caller_workspace == "other":
        caller = _caller(tool_context, other_workspace)
    else:
        caller = tool_context
    target = traces[caller_workspace]
    trace_id = str(target.id)
    reader = install_reader(monkeypatch, target.project, trace_id)

    result = run_tool(tool_name, _params(tool_name, trace_id), caller)

    assert not result.is_error, result.content
    if tool_name == "read_trace_span":
        assert "Own evidence" in result.content
    elif tool_name == "explore_trace_legacy":
        assert result.data["total_spans"] == 1
        assert "shared-span" in result.content
    else:
        assert result.data["status"] == "accepted"
        analysis = TraceErrorAnalysis.objects.get(id=result.data["analysis_id"])
        assert analysis.project_id == target.project_id
    if tool_name in ("read_trace_span", "explore_trace_legacy"):
        reader.list_by_trace.assert_called_once_with(
            trace_id, project_id=str(target.project_id)
        )
