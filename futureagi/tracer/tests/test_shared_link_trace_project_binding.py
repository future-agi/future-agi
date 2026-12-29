"""Regression tests for binding trace share links to their authorized project."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.models.shared_link import AccessType, ResourceType, SharedLink
from tracer.models.trace import Trace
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


def _ch_rows_for_projects(*live_project_ids):
    live_set = {str(pid) for pid in live_project_ids}

    def fake_execute(self_svc, query, params):
        queried = set(params.get("detail_project_ids") or [])
        rows = [
            {"project_id": pid, "latest_is_deleted": 0}
            for pid in sorted(queried & live_set)
        ]
        return SimpleNamespace(data=rows)

    return fake_execute


CH_EXECUTE_PATH = (
    "tracer.services.clickhouse.v2.query_service"
    ".V2AnalyticsQueryService.execute_ch_query"
)


@pytest.mark.django_db
class TestSharedLinkCreateAndListProjectBinding:
    """API create/list scoping when a trace ID exists in multiple projects."""

    def test_create_with_project_id_binds_colliding_trace(
        self, auth_client, organization, workspace
    ):
        project_a = Project.no_workspace_objects.create(
            name="Collide A",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        project_b = Project.no_workspace_objects.create(
            name="Collide B",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        trace_id = str(uuid.uuid4())

        with patch(
            CH_EXECUTE_PATH, new=_ch_rows_for_projects(project_a.id, project_b.id)
        ):
            response = auth_client.post(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": trace_id,
                    "access_type": "restricted",
                    "project_id": str(project_a.id),
                },
                format="json",
            )

        assert response.status_code == 201, response.data
        link = SharedLink.objects.get(id=response.data["result"]["id"])
        assert link.trace_project_id == project_a.id

    def test_create_without_project_id_on_colliding_trace_still_404(
        self, auth_client, organization, workspace
    ):
        project_a = Project.no_workspace_objects.create(
            name="Collide NoPin A",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        project_b = Project.no_workspace_objects.create(
            name="Collide NoPin B",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        trace_id = str(uuid.uuid4())

        with patch(
            CH_EXECUTE_PATH, new=_ch_rows_for_projects(project_a.id, project_b.id)
        ):
            response = auth_client.post(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": trace_id,
                    "access_type": "restricted",
                },
                format="json",
            )

        assert response.status_code == 404

    def test_create_with_project_id_not_holding_trace_or_outside_workspace_404(
        self, auth_client, user, organization, workspace
    ):
        project_a = Project.no_workspace_objects.create(
            name="Pin Miss A",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        project_b = Project.no_workspace_objects.create(
            name="Pin Miss B",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        other_ws = Workspace.objects.create(
            name="Pin Other WS",
            organization=organization,
            is_default=False,
            created_by=user,
        )
        project_other = Project.no_workspace_objects.create(
            name="Pin Other WS Project",
            organization=organization,
            workspace=other_ws,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        trace_id = str(uuid.uuid4())

        with patch(
            CH_EXECUTE_PATH, new=_ch_rows_for_projects(project_b.id, project_other.id)
        ):
            r_miss = auth_client.post(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": trace_id,
                    "project_id": str(project_a.id),
                },
                format="json",
            )
            r_other_ws = auth_client.post(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": trace_id,
                    "project_id": str(project_other.id),
                },
                format="json",
            )

        assert r_miss.status_code == 404
        assert r_other_ws.status_code == 404
        assert not SharedLink.objects.filter(resource_id=trace_id).exists()

    def test_create_project_id_on_non_trace_400(
        self, auth_client, organization, workspace
    ):
        project = Project.no_workspace_objects.create(
            name="NonTrace Proj",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        response = auth_client.post(
            "/tracer/shared-links/",
            {
                "resource_type": "dashboard",
                "resource_id": str(uuid.uuid4()),
                "project_id": str(project.id),
            },
            format="json",
        )
        assert response.status_code == 400

    def test_list_filters_trace_links_by_project_id_and_skips_clickhouse_when_pinned(
        self, auth_client, user, organization, workspace
    ):
        project_a = Project.no_workspace_objects.create(
            name="List A",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        project_b = Project.no_workspace_objects.create(
            name="List B",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        trace_id = str(uuid.uuid4())
        link_a = SharedLink.objects.create(
            resource_type=ResourceType.TRACE.value,
            resource_id=trace_id,
            trace_project_id=project_a.id,
            access_type=AccessType.RESTRICTED,
            created_by=user,
            organization=organization,
            workspace=workspace,
        )
        SharedLink.objects.create(
            resource_type=ResourceType.TRACE.value,
            resource_id=trace_id,
            trace_project_id=project_b.id,
            access_type=AccessType.RESTRICTED,
            created_by=user,
            organization=organization,
            workspace=workspace,
        )

        with patch(CH_EXECUTE_PATH) as mock_ch:
            response = auth_client.get(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": trace_id,
                    "project_id": str(project_a.id),
                },
            )

        assert response.status_code == 200
        assert [item["id"] for item in response.data["result"]] == [str(link_a.id)]
        mock_ch.assert_not_called()

    @pytest.mark.parametrize(
        "params",
        [
            {
                "resource_type": "trace",
                "resource_id": str(uuid.uuid4()),
                "project_id": "not-a-uuid",
            },
            {
                "resource_type": "trace",
                "resource_id": "not-a-uuid",
                "project_id": str(uuid.uuid4()),
            },
        ],
    )
    def test_list_malformed_uuids_return_400(self, auth_client, params):
        response = auth_client.get("/tracer/shared-links/", params)
        assert response.status_code == 400

    def test_list_legacy_link_kept_only_when_unpinned_lookup_matches_and_errors_drop(
        self, auth_client, user, organization, workspace
    ):
        project_a = Project.no_workspace_objects.create(
            name="Legacy A",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        project_b = Project.no_workspace_objects.create(
            name="Legacy B",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        trace_id = str(uuid.uuid4())
        legacy = SharedLink.objects.create(
            resource_type=ResourceType.TRACE.value,
            resource_id=trace_id,
            trace_project_id=None,
            access_type=AccessType.RESTRICTED,
            created_by=user,
            organization=organization,
            workspace=workspace,
        )

        with patch(CH_EXECUTE_PATH, new=_ch_rows_for_projects(project_a.id)):
            r_a = auth_client.get(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": trace_id,
                    "project_id": str(project_a.id),
                },
            )
            r_b = auth_client.get(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": trace_id,
                    "project_id": str(project_b.id),
                },
            )
        assert r_a.status_code == 200
        assert [item["id"] for item in r_a.data["result"]] == [str(legacy.id)]
        assert r_b.status_code == 200
        assert r_b.data["result"] == []

        with patch(
            CH_EXECUTE_PATH, new=_ch_rows_for_projects(project_a.id, project_b.id)
        ):
            r_collide = auth_client.get(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": trace_id,
                    "project_id": str(project_a.id),
                },
            )
        assert r_collide.status_code == 200
        assert r_collide.data["result"] == []

        pinned_a = SharedLink.objects.create(
            resource_type=ResourceType.TRACE.value,
            resource_id=trace_id,
            trace_project_id=project_a.id,
            access_type=AccessType.RESTRICTED,
            created_by=user,
            organization=organization,
            workspace=workspace,
        )
        with patch(CH_EXECUTE_PATH, side_effect=RuntimeError("ch down")):
            r_err = auth_client.get(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": trace_id,
                    "project_id": str(project_a.id),
                },
            )
        assert r_err.status_code == 200
        assert [item["id"] for item in r_err.data["result"]] == [str(pinned_a.id)]

    def test_create_without_workspace_takes_pinned_project_workspace(self):
        org, ws_a, admin, project_a, _ = _make_org_workspace_projects()
        OrganizationMembership.objects.create(
            user=admin, organization=org, role=OrganizationRoles.ADMIN.value
        )
        ws_b = Workspace.objects.create(
            name="ShareBind WS B",
            organization=org,
            is_default=False,
            created_by=admin,
        )
        project_b = Project.no_workspace_objects.create(
            name="Project B Other WS",
            organization=org,
            workspace=ws_b,
            model_type="GenerativeLLM",
            trace_type="observe",
            metadata={},
        )
        trace_id = uuid.uuid4()
        Trace.no_workspace_objects.create(
            id=trace_id,
            project=project_b,
            name="Colliding Trace",
            metadata={},
            input={},
            output={},
        )

        client = APIClient()
        client.force_authenticate(user=admin)
        with patch(
            CH_EXECUTE_PATH, new=_ch_rows_for_projects(project_a.id, project_b.id)
        ):
            response = client.post(
                "/tracer/shared-links/",
                {
                    "resource_type": "trace",
                    "resource_id": str(trace_id),
                    "access_type": "restricted",
                    "project_id": str(project_a.id),
                },
                format="json",
            )

        assert response.status_code == 201, response.data
        link = SharedLink.objects.get(id=response.data["result"]["id"])
        assert link.trace_project_id == project_a.id
        assert link.workspace_id == ws_a.id
