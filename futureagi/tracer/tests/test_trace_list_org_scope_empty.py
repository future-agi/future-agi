"""The org-scoped trace list (no ``project_id``) answers an exact empty page
when the workspace has no observe/experiment project, without reaching
ClickHouse."""

from unittest.mock import MagicMock

import pytest
from rest_framework import status

from accounts.tests.legacy_org_helpers import org_with_workspace, signed_in
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project
from tracer.views import trace as trace_view
from tracer.views.trace import TraceView

LIST_TRACES_URL = "/tracer/trace/list_traces_of_session/"

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]


def _observe_project(organization, workspace, name: str) -> Project:
    return Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
        config=[],
    )


def _member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="trace-list-org",
    )


def test_org_scope_without_projects_returns_empty_page_without_clickhouse(
    monkeypatch,
):
    org, workspace = org_with_workspace("Empty Observe Org")
    other_org, other_workspace = org_with_workspace("Other Observe Org")
    _observe_project(other_org, other_workspace, "Other Org Observe")
    user = _member(org, workspace)
    analytics_cls = MagicMock(side_effect=AssertionError("must not build CH service"))
    clickhouse_list = MagicMock(side_effect=AssertionError("must not query CH"))
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", analytics_cls)
    monkeypatch.setattr(
        TraceView, "_list_traces_of_session_clickhouse", clickhouse_list
    )

    response = signed_in(user, org, workspace).get(LIST_TRACES_URL)
    clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.data["result"]
    assert result["metadata"]["total_rows"] == 0
    assert result["table"] == []
    assert result["config"]
    analytics_cls.assert_not_called()
    clickhouse_list.assert_not_called()


def test_org_scope_with_one_project_reaches_clickhouse_with_its_id(monkeypatch):
    org, workspace = org_with_workspace("One Observe Org")
    project = _observe_project(org, workspace, "Only Observe")
    user = _member(org, workspace)
    captured: list = []

    def fake_clickhouse_list(view_self, request, *args, **kwargs):
        captured.append(kwargs.get("org_project_ids"))
        return view_self._gm.success_response(
            {"metadata": {"total_rows": 0}, "table": [], "config": []}
        )

    monkeypatch.setattr(
        TraceView, "_list_traces_of_session_clickhouse", fake_clickhouse_list
    )
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", MagicMock)

    response = signed_in(user, org, workspace).get(LIST_TRACES_URL)
    clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    assert captured == [[project.id]]
