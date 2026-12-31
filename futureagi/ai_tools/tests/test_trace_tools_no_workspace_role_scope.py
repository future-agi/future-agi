"""Tracing tool project scope follows organization role when workspace is None."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock, Mock

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _make_workspace_user
from ai_tools.base import ToolContext
from ai_tools.registry import registry
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_project, make_trace
from ai_tools.tools.tracing._scope import project_scope_q
from ai_tools.tools.tracing.explore_trace import (
    EXPLORE_TRACE_MAX_SPANS,
    ExploreTraceTool,
)
from ai_tools.tools.web import trace_explorer as explorer
from model_hub.tests.test_eval_playground_call_recording_gate import (
    evidence_execute_for,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import workspace_context
from tracer.models.project import Project
from tracer.services.clickhouse.v2.span_reader import CHSpan
from tracer.tests._falcon_analysis import install_reader

pytestmark = pytest.mark.django_db

ORG_ROLES = {
    "viewer": (
        OrganizationRoles.MEMBER_VIEW_ONLY,
        Level.VIEWER,
        OrganizationRoles.WORKSPACE_VIEWER,
        Level.WORKSPACE_VIEWER,
    ),
    "member": (
        OrganizationRoles.MEMBER,
        Level.MEMBER,
        OrganizationRoles.WORKSPACE_MEMBER,
        Level.WORKSPACE_MEMBER,
    ),
    "workspace_admin": (
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
    ),
    "admin": (
        OrganizationRoles.ADMIN,
        Level.ADMIN,
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
    ),
    "owner": (
        OrganizationRoles.OWNER,
        Level.OWNER,
        OrganizationRoles.WORKSPACE_ADMIN,
        Level.WORKSPACE_ADMIN,
    ),
}

BELOW_ADMIN_ROLES = ("viewer", "member", "workspace_admin")
GLOBAL_ROLES = ("admin", "owner")


def _make_role_user(tool_context, role: str):
    org_role, org_level, ws_role, ws_level = ORG_ROLES[role]
    return _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=org_role,
        org_level=org_level,
        ws_role=ws_role,
        ws_level=ws_level,
        prefix=f"trace-scope-{role}",
    )


@pytest.fixture
def scoped_traces(tool_context):
    """Two projects and traces across the default workspace and a sibling workspace."""
    other_ws = Workspace.objects.create(
        name="Sibling Workspace",
        organization=tool_context.organization,
        is_default=False,
        is_active=True,
        created_by=tool_context.user,
    )
    default_project = make_project(tool_context, name="Default Project")
    other_project = make_project(
        tool_context, name="Sibling Project", workspace=other_ws
    )
    return {
        "default_ws": tool_context.workspace,
        "other_ws": other_ws,
        "default_project": default_project,
        "other_project": other_project,
        "default_trace": make_trace(tool_context, project=default_project),
        "other_trace": make_trace(tool_context, project=other_project),
    }


def _make_ch_span(project: Project, trace_id: str, span_id: str, label: str) -> CHSpan:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    return CHSpan(
        id=span_id,
        project_id=str(project.id),
        trace_id=trace_id,
        parent_span_id="",
        name=label,
        observation_type="llm",
        operation_name="chat",
        start_time=now,
        end_time=now,
        latency_ms=12,
        model="gpt-4o",
        provider="openai",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        cost=0.001,
        status="OK",
        status_message="",
        org_id=str(project.organization_id),
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input=f"Full input for {label}",
        output=f"Full output for {label}",
        tags="[]",
        span_events="[]",
        metadata="{}",
        resource_attrs="{}",
        attributes_extra="{}",
    )


def _install_explorer_reader(monkeypatch, spans_by_id: dict[str, CHSpan]):
    reader = MagicMock()

    def newest_trace_project(trace_id, project_ids):
        held = [
            span.project_id
            for span in spans_by_id.values()
            if span.trace_id == trace_id
        ]
        return next((pid for pid in held if pid in project_ids), None)

    def list_by_trace(trace_id, *, project_id, limit):
        return [
            span
            for span in spans_by_id.values()
            if span.trace_id == trace_id and span.project_id == project_id
        ][:limit]

    def get_span(span_id, project_ids=None):
        allowed = set(project_ids or ())
        span = spans_by_id.get(span_id)
        if span is not None and span.project_id in allowed:
            return span
        return None

    reader.newest_trace_project.side_effect = newest_trace_project
    reader.list_by_trace.side_effect = list_by_trace
    reader.get.side_effect = get_span
    cm = MagicMock()
    cm.__enter__.return_value = reader
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: cm)
    # The explorer reads the recording evidence of every served trace and
    # refuses a trace that has no evidence row. These spans carry no recording
    # marks, so each trace answers with one plain row per span.
    spans_by_trace: dict[str, list[tuple[dict, dict]]] = {}
    for span in spans_by_id.values():
        spans_by_trace.setdefault(span.trace_id, []).append(({}, {}))
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        evidence_execute_for(spans_by_trace),
    )
    return reader


def _call_tool(tool_name: str, params: dict, context: ToolContext, entry: str):
    if entry == "run":
        return run_tool(tool_name, params, context)
    tool = registry.get(tool_name)
    return tool.execute(tool.input_model(**params), context)


@pytest.mark.parametrize("role", BELOW_ADMIN_ROLES)
def test_project_scope_q_returns_no_projects_below_admin_without_workspace(
    tool_context, scoped_traces, role
):
    actor = _make_role_user(tool_context, role)
    context = ToolContext(
        user=actor, organization=tool_context.organization, workspace=None
    )

    project_ids = list(
        Project.no_workspace_objects.filter(
            project_scope_q(context, project_prefix=""), deleted=False
        ).values_list("id", flat=True)
    )

    assert project_ids == []


@pytest.mark.parametrize("role", GLOBAL_ROLES)
def test_project_scope_q_returns_org_projects_for_admin_and_owner_without_workspace(
    tool_context, scoped_traces, role
):
    actor = _make_role_user(tool_context, role)
    context = ToolContext(
        user=actor, organization=tool_context.organization, workspace=None
    )

    project_ids = set(
        Project.no_workspace_objects.filter(
            project_scope_q(context, project_prefix=""), deleted=False
        ).values_list("id", flat=True)
    )

    assert {
        scoped_traces["default_project"].id,
        scoped_traces["other_project"].id,
    } <= project_ids


def test_project_scope_q_denies_removed_admin_foreign_admin_and_missing_user(
    tool_context, scoped_traces
):
    removed_admin = _make_role_user(tool_context, "admin")
    OrganizationMembership.no_workspace_objects.filter(
        user=removed_admin, organization=tool_context.organization
    ).update(is_active=False)

    other_org = Organization.objects.create(name=f"Other Org {uuid.uuid4().hex[:6]}")
    other_org_ws = Workspace.objects.create(
        name="Other Org Default",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=tool_context.user,
    )
    foreign_admin = _make_workspace_user(
        other_org,
        other_org_ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="foreign-admin",
    )

    for actor in (removed_admin, foreign_admin, None):
        context = ToolContext(
            user=actor, organization=tool_context.organization, workspace=None
        )
        assert not Project.no_workspace_objects.filter(
            project_scope_q(context, project_prefix=""), deleted=False
        ).exists()


@pytest.mark.parametrize("entry", ["run", "execute"])
@pytest.mark.parametrize("tool_name", ["read_trace_span", "explore_trace_legacy"])
@pytest.mark.parametrize("role", BELOW_ADMIN_ROLES)
def test_tracing_read_tools_return_no_project_rows_below_admin_without_workspace(
    tool_context, scoped_traces, monkeypatch, role, tool_name, entry
):
    actor = _make_role_user(tool_context, role)
    context = ToolContext(
        user=actor, organization=tool_context.organization, workspace=None
    )
    target = scoped_traces["default_trace"]
    trace_id = str(target.id)
    reader = install_reader(monkeypatch, target.project, trace_id)
    monkeypatch.setattr(
        ExploreTraceTool,
        "_run_chauffeur",
        Mock(return_value={"sub_flows": [], "trace_overview": ""}),
    )
    params = (
        {"trace_id": trace_id, "span_id": "shared-span"}
        if tool_name == "read_trace_span"
        else {"trace_id": trace_id}
    )

    with workspace_context(None, organization=tool_context.organization):
        result = _call_tool(tool_name, params, context, entry)

    assert result.is_error and result.error_code == "NOT_FOUND"
    reader.list_by_trace.assert_not_called()


@pytest.mark.parametrize("tool_name", ["read_trace_span", "explore_trace_legacy"])
@pytest.mark.parametrize("role", GLOBAL_ROLES)
@pytest.mark.parametrize("trace_key", ["default_trace", "other_trace"])
def test_tracing_read_tools_allow_admin_and_owner_across_org_without_workspace(
    tool_context, scoped_traces, monkeypatch, role, tool_name, trace_key
):
    actor = _make_role_user(tool_context, role)
    context = ToolContext(
        user=actor, organization=tool_context.organization, workspace=None
    )
    target = scoped_traces[trace_key]
    trace_id = str(target.id)
    reader = install_reader(monkeypatch, target.project, trace_id)
    monkeypatch.setattr(
        ExploreTraceTool,
        "_run_chauffeur",
        Mock(return_value={"sub_flows": [], "trace_overview": ""}),
    )
    params = (
        {"trace_id": trace_id, "span_id": "shared-span"}
        if tool_name == "read_trace_span"
        else {"trace_id": trace_id}
    )

    with workspace_context(None, organization=tool_context.organization):
        result = run_tool(tool_name, params, context)

    assert not result.is_error, result.content
    if tool_name == "read_trace_span":
        reader.get.assert_called_once_with(
            "shared-span", project_id=str(target.project_id), trace_id=trace_id
        )
        reader.list_by_trace.assert_not_called()
    else:
        reader.list_by_trace.assert_called_once_with(
            trace_id,
            project_id=str(target.project_id),
            limit=EXPLORE_TRACE_MAX_SPANS + 1,
        )


@pytest.mark.parametrize("role", BELOW_ADMIN_ROLES)
def test_explore_trace_blocks_db_reads_below_admin_without_workspace(
    tool_context, scoped_traces, monkeypatch, role
):
    actor = _make_role_user(tool_context, role)
    context = ToolContext(
        user=actor, organization=tool_context.organization, workspace=None
    )
    default_trace = scoped_traces["default_trace"]
    span = _make_ch_span(
        default_trace.project, str(default_trace.id), "span-default", "Secret Span"
    )
    reader = _install_explorer_reader(monkeypatch, {span.id: span})
    eval_id = f"no-ws-{role}"
    explorer.load_context_data(eval_id, "session", {})
    explorer.load_context_data(
        eval_id,
        "trace",
        {"spans": [{"id": span.id, "name": "Summary Only", "status": "OK"}]},
    )
    try:
        with workspace_context(None, organization=tool_context.organization):
            listed = run_tool(
                "explore_trace",
                {
                    "eval_id": eval_id,
                    "root": "session",
                    "action": "list_trace_spans",
                    "query": str(default_trace.id),
                },
                context,
            )
            detail = run_tool(
                "explore_trace",
                {
                    "eval_id": eval_id,
                    "root": "session",
                    "action": "span_detail",
                    "query": span.id,
                },
                context,
            )
            summary_detail = run_tool(
                "explore_trace",
                {
                    "eval_id": eval_id,
                    "root": "trace",
                    "action": "span_detail",
                    "query": span.id,
                },
                context,
            )
            direct = explorer._fetch_full_span(span.id, context=context)
        with workspace_context(
            None, organization=tool_context.organization, user=actor
        ):
            ambient_direct = explorer._fetch_full_span(span.id)
    finally:
        explorer.clear_context_data(eval_id)

    assert listed.data == {"span_count": 0}
    assert detail.is_error and "not found" in detail.content.lower()
    assert not summary_detail.is_error
    assert "Full input for Secret Span" not in summary_detail.content
    assert direct is None
    assert ambient_direct is None
    reader.list_by_trace.assert_not_called()
    reader.get.assert_not_called()


@pytest.mark.parametrize("role", GLOBAL_ROLES)
def test_explore_trace_allows_admin_and_owner_across_org_without_workspace(
    tool_context, scoped_traces, monkeypatch, role
):
    actor = _make_role_user(tool_context, role)
    context = ToolContext(
        user=actor, organization=tool_context.organization, workspace=None
    )
    default_trace = scoped_traces["default_trace"]
    other_trace = scoped_traces["other_trace"]
    default_span = _make_ch_span(
        default_trace.project, str(default_trace.id), "span-default", "Default Span"
    )
    other_span = _make_ch_span(
        other_trace.project, str(other_trace.id), "span-other", "Sibling Span"
    )
    _install_explorer_reader(
        monkeypatch, {default_span.id: default_span, other_span.id: other_span}
    )
    eval_id = f"no-ws-{role}"
    explorer.load_context_data(eval_id, "session", {})
    explorer.load_context_data(
        eval_id,
        "trace",
        {"spans": [{"id": other_span.id, "name": "Summary Only", "status": "OK"}]},
    )
    try:
        with workspace_context(None, organization=tool_context.organization):
            listed_other = run_tool(
                "explore_trace",
                {
                    "eval_id": eval_id,
                    "root": "session",
                    "action": "list_trace_spans",
                    "query": str(other_trace.id),
                },
                context,
            )
            detail_other = run_tool(
                "explore_trace",
                {
                    "eval_id": eval_id,
                    "root": "session",
                    "action": "span_detail",
                    "query": other_span.id,
                },
                context,
            )
            upgraded = run_tool(
                "explore_trace",
                {
                    "eval_id": eval_id,
                    "root": "trace",
                    "action": "span_detail",
                    "query": other_span.id,
                },
                context,
            )
            listed_default = run_tool(
                "explore_trace",
                {
                    "eval_id": eval_id,
                    "root": "session",
                    "action": "list_trace_spans",
                    "query": str(default_trace.id),
                },
                context,
            )
    finally:
        explorer.clear_context_data(eval_id)

    assert not listed_other.is_error and listed_other.data["span_count"] == 1
    assert "Sibling Span" in listed_other.content
    assert not detail_other.is_error
    assert "Full input for Sibling Span" in detail_other.content
    assert not upgraded.is_error
    assert "Full input for Sibling Span" in upgraded.content
    assert not listed_default.is_error and listed_default.data["span_count"] == 1
    assert "Default Span" in listed_default.content


def test_explore_trace_with_workspace_scopes_member_strictly_to_that_workspace(
    tool_context, scoped_traces, monkeypatch
):
    actor = _make_role_user(tool_context, "member")
    context = ToolContext(
        user=actor,
        organization=tool_context.organization,
        workspace=scoped_traces["other_ws"],
    )
    default_trace = scoped_traces["default_trace"]
    other_trace = scoped_traces["other_trace"]
    default_span = _make_ch_span(
        default_trace.project, str(default_trace.id), "span-default", "Default Span"
    )
    other_span = _make_ch_span(
        other_trace.project, str(other_trace.id), "span-other", "Sibling Span"
    )
    _install_explorer_reader(
        monkeypatch, {default_span.id: default_span, other_span.id: other_span}
    )
    eval_id = "ws-scoped-member"
    explorer.load_context_data(eval_id, "session", {})
    try:
        # Even without an ambient workspace_context workspace, ToolContext.workspace
        # pins explore_trace to other_ws and excludes default_ws.
        with workspace_context(None, organization=tool_context.organization):
            own_detail = run_tool(
                "explore_trace",
                {
                    "eval_id": eval_id,
                    "root": "session",
                    "action": "span_detail",
                    "query": other_span.id,
                },
                context,
            )
            foreign_detail = run_tool(
                "explore_trace",
                {
                    "eval_id": eval_id,
                    "root": "session",
                    "action": "span_detail",
                    "query": default_span.id,
                },
                context,
            )
    finally:
        explorer.clear_context_data(eval_id)

    assert not own_detail.is_error
    assert "Full input for Sibling Span" in own_detail.content
    assert foreign_detail.is_error and "not found" in foreign_detail.content.lower()
