"""Submitting trace scores returns NOT_FOUND for an unknown analysis_id."""

import uuid
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from ai_tools.base import ToolResult
from ai_tools.registry import registry
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_project, make_trace, make_trace_error_analysis
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.models.trace_error_analysis import TraceErrorAnalysis
from tracer.tests._falcon_analysis import install_reader, score_params

pytestmark = pytest.mark.django_db


@pytest.fixture
def followups(monkeypatch):
    calls = []
    for path in (
        "tracer.queries.deep_analysis_state.clear",
        "tracer.queries.error_analysis.TraceErrorAnalysisDB"
        ".ingest_trace_error_embeddings",
        "tracer.tasks.error_analysis.cluster_project_errors.delay",
    ):
        mock = Mock()
        monkeypatch.setattr(path, mock)
        calls.append(mock)
    return calls


def _install_root_reader(monkeypatch, trace_id, projects_in_start_order):
    """Stub ClickHouse root lookup honoring project_ids in start-time order."""
    reader = install_reader(monkeypatch, projects_in_start_order[0], trace_id)

    def roots(trace_ids, project_ids=None):
        if trace_id not in trace_ids:
            return {}
        for project in projects_in_start_order:
            pid = str(project.pk)
            if not project_ids or pid in project_ids:
                return {trace_id: (f"root-{pid}", pid)}
        return {}

    reader.root_ids_by_trace_ids.side_effect = roots
    return reader


def _call_scores(params, context, entry):
    if entry == "run":
        return run_tool("submit_trace_scores", params, context)
    tool = registry.get("submit_trace_scores")
    assert tool is not None
    return tool.execute(tool.input_model(**params), context)


def _snapshot():
    return list(TraceErrorAnalysis._base_manager.order_by("pk").values())


def _row(analysis):
    return TraceErrorAnalysis._base_manager.filter(pk=analysis.pk).values().get()


@pytest.mark.parametrize("entry", ["run", "execute"])
@pytest.mark.parametrize("existing_analysis", [False, True])
def test_unknown_analysis_id_returns_not_found_without_updating_or_creating(
    tool_context, monkeypatch, followups, entry, existing_analysis
):
    project = make_project(tool_context, name="Own Project")
    trace = make_trace(tool_context, project=project)
    trace_id = str(trace.id)
    if existing_analysis:
        make_trace_error_analysis(
            tool_context, trace=trace, project=project, insights="Keep existing"
        )
    _install_root_reader(monkeypatch, trace_id, [project])
    before = _snapshot()
    unknown_id = str(uuid.uuid4())
    params = score_params(trace_id) | {"analysis_id": unknown_id}

    result = _call_scores(params, tool_context, entry)

    assert result.is_error
    assert result.error_code == "NOT_FOUND"
    assert result.data is None
    assert result == ToolResult.not_found("Analysis", unknown_id)
    assert _snapshot() == before
    for call in followups:
        call.assert_not_called()


@pytest.mark.parametrize(
    "scope_kind",
    ["sibling_project_without_root", "other_workspace", "other_org"],
)
def test_inaccessible_analysis_id_answers_like_an_unknown_id(
    tool_context, monkeypatch, followups, scope_kind
):
    own_project = make_project(tool_context, name="Own Project")
    trace = make_trace(tool_context, project=own_project)
    trace_id = str(trace.id)
    make_trace_error_analysis(
        tool_context, trace=trace, project=own_project, insights="Keep own"
    )

    if scope_kind == "sibling_project_without_root":
        sibling_project = make_project(tool_context, name="Sibling Project")
        foreign = make_trace_error_analysis(
            tool_context,
            trace=trace,
            project=sibling_project,
            insights="Sibling insights",
        )
        _install_root_reader(monkeypatch, trace_id, [own_project])
    elif scope_kind == "other_workspace":
        other_ws = Workspace.objects.create(
            name="Other Workspace",
            organization=tool_context.organization,
            is_default=False,
            is_active=True,
            created_by=tool_context.user,
        )
        other_project = make_project(
            tool_context, name="Other WS Project", workspace=other_ws
        )
        foreign = make_trace_error_analysis(
            tool_context,
            trace=trace,
            project=other_project,
            insights="Other WS insights",
        )
        _install_root_reader(monkeypatch, trace_id, [other_project, own_project])
    else:
        other_org = Organization.objects.create(name="Other Organization")
        other_user = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other User",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
        )
        other_ws = Workspace.objects.create(
            name="Other Org Workspace",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=other_user,
        )
        other_project = Project.no_workspace_objects.create(
            name="Other Org Project",
            organization=other_org,
            workspace=other_ws,
            user=other_user,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        foreign = make_trace_error_analysis(
            tool_context,
            trace=trace,
            project=other_project,
            insights="Other Org insights",
        )
        _install_root_reader(monkeypatch, trace_id, [other_project, own_project])

    before = _snapshot()
    foreign_id = str(foreign.pk)
    unknown_id = str(uuid.uuid4())

    hidden = run_tool(
        "submit_trace_scores",
        score_params(trace_id) | {"analysis_id": foreign_id},
        tool_context,
    )
    unknown = run_tool(
        "submit_trace_scores",
        score_params(trace_id) | {"analysis_id": unknown_id},
        tool_context,
    )

    assert hidden.is_error and hidden.error_code == "NOT_FOUND"
    assert hidden.data is None
    expected = replace(unknown, content=unknown.content.replace(unknown_id, foreign_id))
    assert hidden == expected
    assert _snapshot() == before
    for call in followups:
        call.assert_not_called()


def test_analysis_id_for_different_trace_in_same_project_returns_not_found(
    tool_context, monkeypatch, followups
):
    project = make_project(tool_context, name="Own Project")
    trace_a = make_trace(tool_context, project=project, name="trace-a")
    trace_b = make_trace(tool_context, project=project, name="trace-b")
    make_trace_error_analysis(
        tool_context, trace=trace_a, project=project, insights="Trace A"
    )
    analysis_b = make_trace_error_analysis(
        tool_context, trace=trace_b, project=project, insights="Trace B"
    )
    _install_root_reader(monkeypatch, str(trace_a.id), [project])
    before = _snapshot()

    params = score_params(str(trace_a.id)) | {"analysis_id": str(analysis_b.pk)}
    result = run_tool("submit_trace_scores", params, tool_context)

    assert result == ToolResult.not_found("Analysis", str(analysis_b.pk))
    assert _snapshot() == before
    for call in followups:
        call.assert_not_called()


@pytest.mark.parametrize("mode", ["named", "latest", "create"])
def test_valid_or_omitted_analysis_id_still_scores_expected_analysis(
    tool_context, monkeypatch, followups, mode
):
    project = make_project(tool_context, name="Own Project")
    trace = make_trace(tool_context, project=project)
    trace_id = str(trace.id)
    _install_root_reader(monkeypatch, trace_id, [project])
    params = score_params(trace_id)

    older = None
    newer = None
    older_before = None
    newer_before = None
    if mode in ("named", "latest"):
        older = make_trace_error_analysis(
            tool_context, trace=trace, project=project, insights="Older insights"
        )
        newer = make_trace_error_analysis(
            tool_context, trace=trace, project=project, insights="Newer insights"
        )
        TraceErrorAnalysis.objects.filter(pk=newer.pk).update(
            analysis_date=older.analysis_date + timedelta(hours=1)
        )
        older_before = _row(older)
        newer_before = _row(newer)
        if mode == "named":
            params["analysis_id"] = str(older.pk)

    result = run_tool("submit_trace_scores", params, tool_context)

    assert not result.is_error, result.content
    assert result.data is not None
    assert result.data["status"] == "accepted"
    clear, ingest, cluster = followups
    clear.assert_called_once_with(trace_id, project_id=str(project.id))
    ingest.assert_called_once_with(trace_id, project_id=str(project.id))
    cluster.assert_called_once_with(str(project.id))

    if mode == "named":
        assert older is not None and newer is not None
        assert result.data["analysis_id"] == str(older.pk)
        older.refresh_from_db()
        assert older.insights == "Requesting project only"
        assert older.overall_score == 2.0
        assert _row(newer) == newer_before
    elif mode == "latest":
        assert older is not None and newer is not None
        assert result.data["analysis_id"] == str(newer.pk)
        newer.refresh_from_db()
        assert newer.insights == "Requesting project only"
        assert newer.overall_score == 2.0
        assert _row(older) == older_before
    else:
        created = TraceErrorAnalysis.objects.get(pk=result.data["analysis_id"])
        assert created.project_id == project.id
        assert created.trace_id == trace.id
        assert created.total_errors == 0
        assert created.agent_version == "falcon-skill-1.0"
        assert created.insights == "Requesting project only"
        assert created.overall_score == 2.0
