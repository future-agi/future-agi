"""Tests for project_workspace_scope_q no-workspace Admin/Owner-only rule."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS
from tracer.models.bulk_export import BulkExportJob
from tracer.models.project import Project
from tracer.services.bulk_export import read_observe_page
from tracer.utils.workspace_scope import (
    project_queryset_for_request,
    project_workspace_scope_q,
)

User = get_user_model()
pytestmark = pytest.mark.django_db


def _make_org_user(org, *, role, level, suffix):
    user = User.objects.create_user(
        email=f"ws-scope-{role.lower()}-{suffix}@example.com",
        password="test-password-123!",
        name=f"User {role}",
        organization=org,
        organization_role=role,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role=role,
        level=level,
        is_active=True,
    )
    return user


def test_no_workspace_authenticated_non_admin_reads_no_projects():
    clear_workspace_context()
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"Scope Org {suffix}")
    owner = _make_org_user(
        org, role=OrganizationRoles.OWNER, level=Level.OWNER, suffix=f"o-{suffix}"
    )
    admin = _make_org_user(
        org, role=OrganizationRoles.ADMIN, level=Level.ADMIN, suffix=f"a-{suffix}"
    )
    member = _make_org_user(
        org, role=OrganizationRoles.MEMBER, level=Level.MEMBER, suffix=f"m-{suffix}"
    )
    workspace = Workspace.no_workspace_objects.create(
        name=f"ws-{suffix}",
        organization=org,
        created_by=owner,
    )
    project = Project.no_workspace_objects.create(
        name=f"Scoped Project {suffix}",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )

    # Unmarked no-workspace request from an authenticated non-Admin/Owner gets no rows.
    member_req = SimpleNamespace(user=member, organization=org, workspace=None)
    assert not project_queryset_for_request(member_req).filter(pk=project.pk).exists()
    assert not Project.no_workspace_objects.filter(
        project_workspace_scope_q(member_req, project_prefix="")
    ).exists()

    # Admin and Owner without a workspace keep org-wide project access.
    for privileged in (admin, owner):
        priv_req = SimpleNamespace(user=privileged, organization=org, workspace=None)
        assert project_queryset_for_request(priv_req).filter(pk=project.pk).exists()

    # Even an Admin/Owner request marked NO_WORKSPACE_ACCESS (e.g. bound key) gets none.
    marked_owner_req = SimpleNamespace(user=owner, organization=org, workspace=None)
    setattr(marked_owner_req, NO_WORKSPACE_ACCESS, True)
    assert not project_queryset_for_request(marked_owner_req).exists()

    # Non-HTTP task scope (no authenticated user) retains org-wide scope.
    task_scope = SimpleNamespace(organization=org, workspace=None)
    assert project_queryset_for_request(task_scope).filter(pk=project.pk).exists()


def test_bulk_export_legacy_no_workspace_project_resolves_default_workspace():
    clear_workspace_context()
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"Export Org {suffix}")
    owner = _make_org_user(
        org, role=OrganizationRoles.OWNER, level=Level.OWNER, suffix=f"eo-{suffix}"
    )
    member_in_default = _make_org_user(
        org, role=OrganizationRoles.MEMBER, level=Level.MEMBER, suffix=f"em1-{suffix}"
    )
    member_without_default = _make_org_user(
        org, role=OrganizationRoles.MEMBER, level=Level.MEMBER, suffix=f"em2-{suffix}"
    )
    default_ws = Workspace.no_workspace_objects.create(
        name=f"default-ws-{suffix}",
        organization=org,
        created_by=owner,
        is_default=True,
        is_active=True,
    )
    org_membership = OrganizationMembership.no_workspace_objects.get(
        user=member_in_default, organization=org
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=default_ws,
        user=member_in_default,
        organization_membership=org_membership,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    legacy_project = Project.no_workspace_objects.create(
        name=f"Legacy Project {suffix}",
        organization=org,
        workspace=None,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )

    job_allowed = BulkExportJob.objects.create(
        project=legacy_project,
        created_by=member_in_default,
        row_type="traces",
        filters={},
    )
    seen_workspaces = []

    def _fake_list_traces(_view, request_obj, **_kwargs):
        seen_workspaces.append(request_obj.workspace)
        return SimpleNamespace(
            status_code=200,
            data={
                "result": {
                    "metadata": {"total_rows": 0, "query_complete": True},
                    "table": [],
                    "config": [],
                }
            },
        )

    with (
        patch(
            "tracer.serializers.bulk_export.validate_export_query",
            return_value={},
        ),
        patch(
            "tracer.views.trace.TraceView.list_traces_of_session",
            new=_fake_list_traces,
        ),
    ):
        page = read_observe_page(job_allowed, None)

    assert page.complete is True
    assert seen_workspaces == [default_ws]

    job_denied = BulkExportJob.objects.create(
        project=legacy_project,
        created_by=member_without_default,
        row_type="traces",
        filters={},
    )
    with pytest.raises(ValueError, match="Export workspace is no longer available"):
        read_observe_page(job_denied, None)
