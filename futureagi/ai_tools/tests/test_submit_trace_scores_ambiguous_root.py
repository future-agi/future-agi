"""Submitting trace scores rejects a trace id rooting in multiple in-scope projects."""

import uuid
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest

from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _make_workspace_user
from ai_tools.registry import registry
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_project
from tfc.constants.levels import Level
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


def _install_multi_root_reader(monkeypatch, trace_id, projects_in_start_order):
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
    return tool.execute(tool.input_model(**params), context)


def _snapshot():
    return list(TraceErrorAnalysis._base_manager.order_by("pk").values())


@pytest.mark.parametrize("entry", ["run", "execute"])
@pytest.mark.parametrize("existing_analyses", [False, True])
def test_scores_refuse_trace_rooting_in_two_in_scope_projects(
    tool_context, monkeypatch, followups, entry, existing_analyses
):
    project_a = make_project(tool_context, name="Alpha Project")
    project_b = make_project(tool_context, name="Beta Project")
    trace_id = str(uuid.uuid4())
    if existing_analyses:
        first = TraceErrorAnalysis.objects.create(
            project=project_a, trace_id=trace_id, insights="Alpha notes"
        )
        second = TraceErrorAnalysis.objects.create(
            project=project_b, trace_id=trace_id, insights="Beta notes"
        )
        TraceErrorAnalysis.objects.filter(pk=second.pk).update(
            analysis_date=first.analysis_date + timedelta(minutes=5)
        )
    _install_multi_root_reader(monkeypatch, trace_id, [project_a, project_b])
    before = _snapshot()

    result = _call_scores(score_params(trace_id), tool_context, entry)

    assert result.is_error
    assert result.error_code == "VALIDATION_ERROR"
    assert str(project_a.pk) not in result.content
    assert str(project_b.pk) not in result.content
    assert "Alpha Project" not in result.content
    assert "Beta Project" not in result.content
    assert _snapshot() == before
    for call in followups:
        call.assert_not_called()


@pytest.mark.parametrize("kind", ["unknown", "other-workspace", "project-without-root"])
def test_scores_refuse_ambiguous_trace_when_analysis_id_cannot_pin_project(
    tool_context, monkeypatch, followups, kind
):
    project_a = make_project(tool_context, name="Alpha Project")
    project_b = make_project(tool_context, name="Beta Project")
    trace_id = str(uuid.uuid4())
    _install_multi_root_reader(monkeypatch, trace_id, [project_a, project_b])

    if kind == "unknown":
        analysis_id = str(uuid.uuid4())
    elif kind == "other-workspace":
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
        other_analysis = TraceErrorAnalysis.objects.create(
            project=other_project, trace_id=trace_id, insights="Other WS"
        )
        analysis_id = str(other_analysis.pk)
    else:
        project_c = make_project(tool_context, name="Gamma Project")
        unrooted = TraceErrorAnalysis.objects.create(
            project=project_c, trace_id=trace_id, insights="No root in CH"
        )
        analysis_id = str(unrooted.pk)

    before = _snapshot()
    params = score_params(trace_id) | {"analysis_id": analysis_id}

    result = run_tool("submit_trace_scores", params, tool_context)

    assert result.is_error
    assert result.error_code == "VALIDATION_ERROR"
    assert _snapshot() == before
    for call in followups:
        call.assert_not_called()


def test_scores_succeed_when_only_one_of_multiple_in_scope_projects_holds_root(
    tool_context, monkeypatch, followups
):
    project_a = make_project(tool_context, name="Alpha Project")
    project_b = make_project(tool_context, name="Beta Project")
    trace_id = str(uuid.uuid4())
    _install_multi_root_reader(monkeypatch, trace_id, [project_b])

    result = run_tool("submit_trace_scores", score_params(trace_id), tool_context)

    assert not result.is_error, result.content
    saved = TraceErrorAnalysis.objects.get(pk=result.data["analysis_id"])
    assert saved.project_id == project_b.id
    assert not TraceErrorAnalysis.objects.filter(project=project_a).exists()
    clear, ingest, cluster = followups
    clear.assert_called_once_with(trace_id, project_id=str(project_b.id))
    ingest.assert_called_once_with(trace_id, project_id=str(project_b.id))
    cluster.assert_called_once_with(str(project_b.id))


def test_scores_succeed_on_ambiguous_trace_when_named_analysis_pins_project(
    tool_context, monkeypatch, followups
):
    project_a = make_project(tool_context, name="Alpha Project")
    project_b = make_project(tool_context, name="Beta Project")
    trace_id = str(uuid.uuid4())
    analysis_a = TraceErrorAnalysis.objects.create(
        project=project_a, trace_id=trace_id, insights="Keep Alpha"
    )
    analysis_b = TraceErrorAnalysis.objects.create(
        project=project_b, trace_id=trace_id, insights="Update Beta"
    )
    reader = _install_multi_root_reader(monkeypatch, trace_id, [project_a, project_b])

    params = score_params(trace_id) | {"analysis_id": str(analysis_b.pk)}
    result = run_tool("submit_trace_scores", params, tool_context)

    assert not result.is_error, result.content
    assert result.data["analysis_id"] == str(analysis_b.pk)
    reader.root_ids_by_trace_ids.assert_called_once_with(
        [trace_id], project_ids=[str(project_b.id)]
    )
    analysis_a.refresh_from_db()
    analysis_b.refresh_from_db()
    assert analysis_a.insights == "Keep Alpha"
    assert analysis_b.insights == "Requesting project only"


def test_scores_ignore_deleted_project_and_other_workspace_roots(
    tool_context, monkeypatch, followups
):
    project_live = make_project(tool_context, name="Live Project")
    project_deleted = make_project(tool_context, name="Deleted Project")
    Project.no_workspace_objects.filter(pk=project_deleted.pk).update(deleted=True)
    other_ws = Workspace.objects.create(
        name="Other Workspace",
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )
    project_other_ws = make_project(
        tool_context, name="Other WS Project", workspace=other_ws
    )
    trace_id = str(uuid.uuid4())
    _install_multi_root_reader(
        monkeypatch, trace_id, [project_deleted, project_other_ws, project_live]
    )

    result = run_tool("submit_trace_scores", score_params(trace_id), tool_context)

    assert not result.is_error, result.content
    saved = TraceErrorAnalysis.objects.get(pk=result.data["analysis_id"])
    assert saved.project_id == project_live.id


def test_scores_refuse_viewer_with_permission_denied_before_ambiguity_check(
    tool_context, monkeypatch, followups
):
    project_a = make_project(tool_context, name="Alpha Project")
    project_b = make_project(tool_context, name="Beta Project")
    trace_id = str(uuid.uuid4())
    reader = _install_multi_root_reader(monkeypatch, trace_id, [project_a, project_b])
    viewer_user = _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="ambiguous-viewer",
    )
    viewer_ctx = replace(tool_context, user=viewer_user)
    before = _snapshot()

    result = run_tool("submit_trace_scores", score_params(trace_id), viewer_ctx)

    assert result.is_error
    assert result.error_code == "PERMISSION_DENIED"
    reader.root_ids_by_trace_ids.assert_called_once()
    assert _snapshot() == before
    for call in followups:
        call.assert_not_called()
