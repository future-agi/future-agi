"""Regression tests for binding trace share links to their authorized project."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from tracer.models.project import Project
from tracer.models.shared_link import AccessType, ResourceType, SharedLink
from tracer.views import shared_link as shared_link_views


def _make_org_workspace_projects():
    org = Organization.objects.create(name=f"ShareBind Org {uuid.uuid4().hex[:6]}")
    user = User.objects.create_user(
        email=f"sharebind-{uuid.uuid4().hex[:6]}@example.com",
        password="test-password-123!",
        organization=org,
        is_active=True,
    )
    workspace = Workspace.objects.create(
        name="ShareBind WS",
        organization=org,
        is_default=True,
        created_by=user,
    )
    project_a = Project.no_workspace_objects.create(
        name="Project A",
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={},
    )
    project_b = Project.no_workspace_objects.create(
        name="Project B",
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
        metadata={},
    )
    return org, workspace, user, project_a, project_b


@pytest.mark.django_db
class TestSharedLinkTraceProjectBinding:
    """Trace share links remain bound to their originally authorized project."""

    def test_bound_project_refuses_reused_trace_id_in_other_project(self):
        org, workspace, user, project_a, project_b = _make_org_workspace_projects()
        trace_id = str(uuid.uuid4())
        link = SharedLink.objects.create(
            resource_type=ResourceType.TRACE.value,
            resource_id=trace_id,
            trace_project_id=project_a.id,
            access_type=AccessType.PUBLIC,
            created_by=user,
            organization=org,
            workspace=workspace,
        )

        # Original trace in project_a is deleted; project_b now holds the same trace_id.
        seen_queries = []

        def fake_execute(self_svc, query, params):
            queried_projects = set(params.get("detail_project_ids") or [])
            seen_queries.append(queried_projects)
            rows = []
            if str(project_a.id) in queried_projects:
                rows.append({"project_id": str(project_a.id), "latest_is_deleted": 1})
            if str(project_b.id) in queried_projects:
                rows.append({"project_id": str(project_b.id), "latest_is_deleted": 0})
            return SimpleNamespace(data=rows)

        with patch(
            "tracer.services.clickhouse.v2.query_service"
            ".V2AnalyticsQueryService.execute_ch_query",
            new=fake_execute,
        ):
            resolved = shared_link_views._resolve_bound_shared_trace_project_id(
                trace_id,
                link.trace_project_id,
                link.organization,
                link.workspace,
            )

        assert resolved is None
        assert seen_queries == [{str(project_a.id)}]

    def test_bound_project_resolves_only_when_original_project_is_live(self):
        org, workspace, user, project_a, project_b = _make_org_workspace_projects()
        trace_id = str(uuid.uuid4())
        link = SharedLink.objects.create(
            resource_type=ResourceType.TRACE.value,
            resource_id=trace_id,
            trace_project_id=project_a.id,
            access_type=AccessType.PUBLIC,
            created_by=user,
            organization=org,
            workspace=workspace,
        )

        seen_queries = []

        def fake_execute(self_svc, query, params):
            queried_projects = set(params.get("detail_project_ids") or [])
            seen_queries.append(queried_projects)
            rows = []
            if str(project_a.id) in queried_projects:
                rows.append({"project_id": str(project_a.id), "latest_is_deleted": 0})
            if str(project_b.id) in queried_projects:
                rows.append({"project_id": str(project_b.id), "latest_is_deleted": 0})
            return SimpleNamespace(data=rows)

        with patch(
            "tracer.services.clickhouse.v2.query_service"
            ".V2AnalyticsQueryService.execute_ch_query",
            new=fake_execute,
        ):
            resolved = shared_link_views._resolve_bound_shared_trace_project_id(
                trace_id,
                link.trace_project_id,
                link.organization,
                link.workspace,
            )

        assert resolved == str(project_a.id)
        assert seen_queries == [{str(project_a.id)}]

    def test_bound_project_outside_link_workspace_is_refused(self):
        org, workspace, user, _project_a, _project_b = _make_org_workspace_projects()
        other_ws = Workspace.objects.create(
            name="Other WS",
            organization=org,
            is_default=False,
            created_by=user,
        )
        project_other = Project.no_workspace_objects.create(
            name="Other WS Project",
            organization=org,
            workspace=other_ws,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        trace_id = str(uuid.uuid4())

        with patch(
            "tracer.services.clickhouse.v2.query_service"
            ".V2AnalyticsQueryService.execute_ch_query"
        ) as mock_query:
            resolved = shared_link_views._resolve_bound_shared_trace_project_id(
                trace_id,
                project_other.id,
                org,
                workspace,
            )

        assert resolved is None
        mock_query.assert_not_called()
