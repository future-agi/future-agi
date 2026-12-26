"""Regression tests for Error Feed default-workspace access to no-workspace projects."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.project import Project
from tracer.views.feed._permissions import get_accessible_project_ids

pytestmark = pytest.mark.django_db


def test_error_feed_default_workspace_member_sees_no_workspace_projects_and_other_workspace_does_not(
    organization, workspace
):
    """Default-workspace members include organization projects with workspace=None;
    non-default workspace members see only their own workspace's projects."""
    if not workspace.is_default:
        Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_default=True)
        workspace.refresh_from_db()

    other_ws = Workspace.no_workspace_objects.create(
        name=f"Secondary WS {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
    )
    other_org = Organization.objects.create(
        name=f"Other Feed Org {uuid.uuid4().hex[:6]}"
    )

    default_member = User.objects.create_user(
        email=f"default-ws-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="default-ws-member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=default_member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=default_member,
        workspace=workspace,
        level=Level.MEMBER,
        is_active=True,
    )

    secondary_member = User.objects.create_user(
        email=f"secondary-ws-{uuid.uuid4().hex[:8]}@example.com",
        password="testpassword123",
        name="secondary-ws-member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=secondary_member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=secondary_member,
        workspace=other_ws,
        level=Level.MEMBER,
        is_active=True,
    )

    model_type = AIModel.ModelTypes.choices[0][0]
    proj_default = Project.no_workspace_objects.create(
        name=f"Default WS Project {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=model_type,
        trace_type="observe",
    )
    proj_no_ws = Project.no_workspace_objects.create(
        name=f"No WS Project {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=None,
        model_type=model_type,
        trace_type="observe",
    )
    Project.no_workspace_objects.filter(pk=proj_no_ws.pk).update(workspace=None)
    proj_no_ws.refresh_from_db()
    assert proj_no_ws.workspace_id is None
    proj_other_ws = Project.no_workspace_objects.create(
        name=f"Other WS Project {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=other_ws,
        model_type=model_type,
        trace_type="observe",
    )
    proj_other_org_no_ws = Project.no_workspace_objects.create(
        name=f"Other Org No WS Project {uuid.uuid4().hex[:6]}",
        organization=other_org,
        workspace=None,
        model_type=model_type,
        trace_type="observe",
    )
    Project.no_workspace_objects.filter(pk=proj_other_org_no_ws.pk).update(
        workspace=None
    )
    proj_other_org_no_ws.refresh_from_db()
    assert proj_other_org_no_ws.workspace_id is None

    try:
        set_workspace_context(workspace=workspace)
        default_req = SimpleNamespace(
            user=default_member,
            organization=organization,
            workspace=workspace,
        )
        default_ids = set(get_accessible_project_ids(default_req))
        assert str(proj_default.id) in default_ids
        assert str(proj_no_ws.id) in default_ids
        assert str(proj_other_ws.id) not in default_ids
        assert str(proj_other_org_no_ws.id) not in default_ids

        set_workspace_context(workspace=other_ws)
        secondary_req = SimpleNamespace(
            user=secondary_member,
            organization=organization,
            workspace=other_ws,
        )
        secondary_ids = set(get_accessible_project_ids(secondary_req))
        assert str(proj_other_ws.id) in secondary_ids
        assert str(proj_no_ws.id) not in secondary_ids
        assert str(proj_default.id) not in secondary_ids
        assert str(proj_other_org_no_ws.id) not in secondary_ids
    finally:
        set_workspace_context(workspace=None)
