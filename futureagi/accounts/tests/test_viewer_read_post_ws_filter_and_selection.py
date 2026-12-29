"""Regression tests for read-only POST viewer exemptions, workspace member status
filter validation, and stale workspace selection handling for seatless members."""

import uuid
from types import SimpleNamespace

import pytest
from django.test import RequestFactory
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from accounts.authentication import (
    APIKeyAuthentication,
    _is_workspace_write_exempt_view,
)
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import OrganizationRoles, Workspace, WorkspaceMembership
from model_hub.views.ai_filter import AIFilterView
from model_hub.views.develop_dataset import ExistingKnowledgeBaseView
from tfc.constants.levels import Level
from tracer.views.bulk_export import BulkExportCreateView
from tracer.views.dashboard import DashboardViewSet
from tracer.views.monitor import UserAlertMonitorView
from tracer.views.project import ProjectView
from tracer.views.trace_session import TraceSessionView
from tracer.views.trace_skills import TraceSkillsView

pytestmark = pytest.mark.django_db


def test_viewer_read_only_post_handlers_are_marked_read_post():
    """All read-only POST graph, dashboard, KB, and alert-preview handlers allow Viewers."""
    handlers = [
        (TraceSessionView, "get_session_graph_data"),
        (ProjectView, "get_user_metrics"),
        (ProjectView, "get_users_aggregate_graph_data"),
        (ProjectView, "get_user_graph_data"),
        (DashboardViewSet, "query"),
        (UserAlertMonitorView, "preview_graph"),
    ]
    for viewset_cls, action_name in handlers:
        method = getattr(viewset_cls, action_name)
        assert getattr(method, "_read_query_post", False) is True, (
            f"{viewset_cls.__name__}.{action_name} missing _read_query_post"
        )
        req = SimpleNamespace(
            method="POST",
            resolver_match=SimpleNamespace(
                func=SimpleNamespace(cls=viewset_cls, actions={"post": action_name})
            ),
        )
        assert _is_workspace_write_exempt_view(req) is True

    assert getattr(ExistingKnowledgeBaseView.post, "_read_query_post", False) is True
    kb_req = SimpleNamespace(
        method="POST",
        resolver_match=SimpleNamespace(
            func=SimpleNamespace(cls=ExistingKnowledgeBaseView)
        ),
    )
    assert _is_workspace_write_exempt_view(kb_req) is True

    assert getattr(BulkExportCreateView.post, "_read_query_post", False) is True
    export_req = SimpleNamespace(
        method="POST",
        resolver_match=SimpleNamespace(func=SimpleNamespace(cls=BulkExportCreateView)),
    )
    assert _is_workspace_write_exempt_view(export_req) is True

    assert getattr(AIFilterView.post, "_read_query_post", False) is True
    ai_filter_req = SimpleNamespace(
        method="POST",
        resolver_match=SimpleNamespace(func=SimpleNamespace(cls=AIFilterView)),
    )
    assert _is_workspace_write_exempt_view(ai_filter_req) is True

    assert getattr(TraceSkillsView.post, "_read_query_post", False) is True
    projection_req = SimpleNamespace(
        method="POST",
        resolver_match=SimpleNamespace(func=SimpleNamespace(cls=TraceSkillsView)),
    )
    assert _is_workspace_write_exempt_view(projection_req) is True


def test_workspace_members_accepts_deactivated_status_filter(organization, workspace):
    """GET /accounts/workspace/<id>/members/?filter_status=Deactivated returns 200."""
    owner = User.objects.create_user(
        email=f"wsfilter-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Owner",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
        is_active=True,
    )
    org_m = OrganizationMembership.no_workspace_objects.create(
        user=owner,
        organization=organization,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    WorkspaceMembership._base_manager.create(
        user=owner,
        workspace=workspace,
        organization_membership=org_m,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    client = APIClient()
    client.force_authenticate(user=owner)
    client.credentials(
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    resp = client.get(
        f"/accounts/workspace/{workspace.id}/members/?filter_status=Deactivated"
    )
    assert resp.status_code == 200, resp.content


def test_seatless_member_stale_workspace_header_returns_selection_denied(
    organization, workspace
):
    """A seatless member with a stale X-Workspace-Id gets tenant_selection_unavailable."""
    member = User.objects.create_user(
        email=f"seatless-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Seatless Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )

    request = RequestFactory().get(
        "/accounts/user-info/", HTTP_X_WORKSPACE_ID=str(workspace.id)
    )
    auth = APIKeyAuthentication()

    with pytest.raises(PermissionDenied) as exc_info:
        auth._get_requested_workspace(request, member, organization)

    assert exc_info.value.get_codes() == "tenant_selection_unavailable"


def test_member_with_other_seat_wrong_workspace_keeps_plain_403(
    organization, workspace
):
    """A member with an active seat elsewhere still gets plain PermissionDenied for a foreign workspace."""
    other_ws = Workspace.objects.create(
        name=f"Seated WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_active=True,
        created_by=workspace.created_by,
    )
    member = User.objects.create_user(
        email=f"seated-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Seated Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=True,
    )
    org_m = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    WorkspaceMembership._base_manager.create(
        user=member,
        workspace=other_ws,
        organization_membership=org_m,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    request = RequestFactory().get(
        "/accounts/user-info/", HTTP_X_WORKSPACE_ID=str(workspace.id)
    )
    auth = APIKeyAuthentication()

    with pytest.raises(PermissionDenied) as exc_info:
        auth._get_requested_workspace(request, member, organization)

    assert exc_info.value.get_codes() != "tenant_selection_unavailable"
