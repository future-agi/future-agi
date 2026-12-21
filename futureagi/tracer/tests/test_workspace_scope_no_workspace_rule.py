"""Tests for project_workspace_scope_q no-workspace Admin/Owner-only rule."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS
from tracer.models.project import Project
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
