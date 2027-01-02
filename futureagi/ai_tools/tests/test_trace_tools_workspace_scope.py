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
from datetime import timedelta
from unittest.mock import Mock

import pytest

from accounts.models.workspace import Workspace
from ai_tools.base import ToolContext
from ai_tools.registry import registry
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_project, make_trace, make_trace_error_analysis
from ai_tools.tools.tracing.explore_trace import EXPLORE_TRACE_MAX_SPANS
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
    reader.get.assert_not_called()
    if tool_name not in {
        "submit_trace_scores",
        "explore_trace_legacy",
        "read_trace_span",
        "submit_trace_finding",
    }:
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
    if tool_name == "read_trace_span":
        reader.get.assert_called_once_with(
            "shared-span", project_id=str(target.project_id), trace_id=trace_id
        )
        reader.list_by_trace.assert_not_called()
    elif tool_name == "explore_trace_legacy":
        reader.list_by_trace.assert_called_once_with(
            trace_id,
            project_id=str(target.project_id),
            limit=EXPLORE_TRACE_MAX_SPANS + 1,
        )


def _row(analysis):
    return TraceErrorAnalysis.objects.filter(pk=analysis.pk).values().get()


@pytest.fixture
def collision(tool_context, other_workspace, monkeypatch):
    """One trace id with a root and an analysis in a project of each workspace.

    The other workspace's root starts first and its analysis is the latest, so
    a lookup by trace id alone lands on the other workspace's rows.
    """
    own_project = make_project(tool_context, name="Own Project")
    other_project = make_project(
        tool_context, name="Other Project", workspace=other_workspace
    )
    trace = make_trace(tool_context, project=own_project)
    trace_id = str(trace.id)
    own = make_trace_error_analysis(tool_context, trace=trace)
    other = make_trace_error_analysis(
        tool_context, trace=trace, project=other_project, insights="Other insights"
    )
    TraceErrorAnalysis.objects.filter(pk=other.pk).update(
        analysis_date=own.analysis_date + timedelta(hours=1)
    )
    reader = install_reader(monkeypatch, other_project, trace_id)

    def roots(trace_ids, project_ids=None):
        # The first root by start time wins; no project filter reads them all.
        for project in (other_project, own_project):
            if not project_ids or str(project.pk) in project_ids:
                return {trace_id: ("shared-span", str(project.pk))}
        return {}

    reader.root_ids_by_trace_ids.side_effect = roots
    return {
        "trace_id": trace_id,
        "own": own,
        "own_before": _row(own),
        "other": other,
        "other_before": _row(other),
    }


@pytest.mark.parametrize("pass_other_id", [True, False])
def test_scores_for_a_shared_trace_id_stay_in_the_callers_project(
    tool_context, collision, stub_followups, pass_other_id
):
    from tracer.queries.error_analysis import TraceErrorAnalysisDB

    other_id = str(collision["other"].pk)
    params = score_params(collision["trace_id"])
    if pass_other_id:
        params["analysis_id"] = other_id

    result = run_tool("submit_trace_scores", params, tool_context)

    if pass_other_id:
        assert result.is_error and result.error_code == "NOT_FOUND"
        assert result.data is None
        assert _row(collision["own"]) == collision["own_before"]
        assert _row(collision["other"]) == collision["other_before"]
        TraceErrorAnalysisDB.ingest_trace_error_embeddings.assert_not_called()
        return

    assert not result.is_error, result.content
    assert result.data["analysis_id"] == str(collision["own"].pk)
    assert other_id not in result.content
    assert other_id not in str(result.data)
    own = TraceErrorAnalysis.objects.get(pk=collision["own"].pk)
    assert own.insights == "Requesting project only"
    assert _row(collision["other"]) == collision["other_before"]
    TraceErrorAnalysisDB.ingest_trace_error_embeddings.assert_called_once_with(
        collision["trace_id"], project_id=str(collision["own"].project_id)
    )


def test_scores_for_a_named_analysis_use_its_own_project(
    tool_context, monkeypatch, stub_followups
):
    """With the trace id in two of the caller's projects, the named analysis
    decides the project even when the other project's root starts first."""
    named_project = make_project(tool_context, name="Named Project")
    earlier_project = make_project(tool_context, name="Earlier Project")
    trace = make_trace(tool_context, project=named_project)
    trace_id = str(trace.id)
    named = make_trace_error_analysis(tool_context, trace=trace)
    reader = install_reader(monkeypatch, earlier_project, trace_id)

    def roots(trace_ids, project_ids=None):
        for project in (earlier_project, named_project):
            if not project_ids or str(project.pk) in project_ids:
                return {trace_id: ("shared-span", str(project.pk))}
        return {}

    reader.root_ids_by_trace_ids.side_effect = roots
    params = score_params(trace_id) | {"analysis_id": str(named.pk)}

    result = run_tool("submit_trace_scores", params, tool_context)

    assert not result.is_error, result.content
    assert result.data["analysis_id"] == str(named.pk)
    assert not TraceErrorAnalysis.objects.filter(project=earlier_project).exists()
    named.refresh_from_db()
    assert named.insights == "Requesting project only"


def test_finding_for_a_shared_trace_id_leaves_the_other_analysis_alone(
    tool_context, collision
):
    other_id = str(collision["other"].pk)
    params = finding_params(collision["trace_id"]) | {"analysis_id": other_id}

    result = run_tool("submit_trace_finding", params, tool_context)

    assert not result.is_error, result.content
    assert result.data["analysis_id"] != other_id
    assert other_id not in result.content
    assert other_id not in str(result.data)
    created = TraceErrorAnalysis.objects.get(pk=result.data["analysis_id"])
    assert created.project_id == collision["own"].project_id
    assert _row(collision["other"]) == collision["other_before"]
    assert not TraceErrorDetail.objects.filter(analysis=collision["other"]).exists()
