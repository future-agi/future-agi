import uuid
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion

User = get_user_model()


def request_for(user, organization, workspace):
    """Return a request-shaped identity with exact user/organization/workspace attributes."""
    clear_workspace_context()
    return SimpleNamespace(user=user, organization=organization, workspace=workspace)


def dispatch_get(
    view, path, *, user, organization, workspace, query=None, **view_kwargs
):
    """Dispatch a GET request with explicit identity bound through dispatch and rendering."""
    clear_workspace_context()
    factory = APIRequestFactory()
    request = factory.get(path, data=query or {})
    request.organization = organization
    request.workspace = workspace
    if user is not None:
        force_authenticate(request, user=user)
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        response = view(request, **view_kwargs)
        if hasattr(response, "render"):
            response.render()
        return response
    finally:
        clear_workspace_context()


def _make_user(email, primary_org, role=OrganizationRoles.MEMBER):
    user = User.objects.create_user(
        email=email,
        password="test-password-123!",
        name=email.split("@")[0],
        organization=primary_org,
        organization_role=role,
        is_active=True,
    )
    return user


def _add_org_membership(user, organization, *, role, level, is_active=True):
    return OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=role,
        level=level,
        is_active=is_active,
    )


def _make_project(organization, workspace, name, *, deleted=False):
    project = Project.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        deleted=deleted,
    )
    version = ProjectVersion.no_workspace_objects.create(
        project=project,
        name=f"{name}-v1",
        version="v1",
    )
    return project, version


@pytest.fixture
def no_workspace_layout(db):
    """Seed two organizations, workspaces, projects, child versions, and role actors."""
    clear_workspace_context()
    suffix = uuid.uuid4().hex[:8]

    org_a = Organization.objects.create(name=f"Org A {suffix}")
    org_b = Organization.objects.create(name=f"Org B {suffix}")

    w1 = Workspace.no_workspace_objects.create(
        name=f"A Default {suffix}", organization=org_a, is_default=True
    )
    w2 = Workspace.no_workspace_objects.create(
        name=f"A Secondary {suffix}", organization=org_a, is_default=False
    )
    w3 = Workspace.no_workspace_objects.create(
        name=f"B Default {suffix}", organization=org_b, is_default=True
    )

    p1, v1 = _make_project(org_a, w1, f"P1-{suffix}")
    p2, v2 = _make_project(org_a, w2, f"P2-{suffix}")
    p0, v0 = _make_project(org_a, None, f"P0-{suffix}")
    p_deleted, v_deleted = _make_project(org_a, w1, f"PDel-{suffix}", deleted=True)
    pb, vb = _make_project(org_b, w3, f"PB-{suffix}")
    pb0, vb0 = _make_project(org_b, None, f"PB0-{suffix}")

    member_a = _make_user(f"member-a-{suffix}@example.com", org_a)
    _add_org_membership(
        member_a, org_a, role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )

    viewer_a = _make_user(f"viewer-a-{suffix}@example.com", org_a)
    _add_org_membership(
        viewer_a, org_a, role=OrganizationRoles.MEMBER_VIEW_ONLY, level=Level.VIEWER
    )

    w2_member = _make_user(f"w2-member-{suffix}@example.com", org_a)
    _add_org_membership(
        w2_member, org_a, role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=w2,
        user=w2_member,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
    )

    admin_a = _make_user(
        f"admin-a-{suffix}@example.com", org_a, role=OrganizationRoles.ADMIN
    )
    _add_org_membership(admin_a, org_a, role=OrganizationRoles.ADMIN, level=Level.ADMIN)

    owner_a = _make_user(
        f"owner-a-{suffix}@example.com", org_a, role=OrganizationRoles.OWNER
    )
    _add_org_membership(owner_a, org_a, role=OrganizationRoles.OWNER, level=Level.OWNER)

    inactive_admin_a = _make_user(
        f"inactive-admin-a-{suffix}@example.com", org_a, role=OrganizationRoles.ADMIN
    )
    _add_org_membership(
        inactive_admin_a,
        org_a,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        is_active=False,
    )

    admin_b_member_a = _make_user(
        f"admin-b-member-a-{suffix}@example.com", org_b, role=OrganizationRoles.ADMIN
    )
    _add_org_membership(
        admin_b_member_a, org_b, role=OrganizationRoles.ADMIN, level=Level.ADMIN
    )
    _add_org_membership(
        admin_b_member_a, org_a, role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )

    clear_workspace_context()
    try:
        yield SimpleNamespace(
            org_a=org_a,
            org_b=org_b,
            w1=w1,
            w2=w2,
            w3=w3,
            p0=p0,
            p1=p1,
            p2=p2,
            p_deleted=p_deleted,
            pb=pb,
            pb0=pb0,
            v0=v0,
            v1=v1,
            v2=v2,
            v_deleted=v_deleted,
            vb=vb,
            vb0=vb0,
            member_a=member_a,
            viewer_a=viewer_a,
            w2_member=w2_member,
            admin_a=admin_a,
            owner_a=owner_a,
            inactive_admin_a=inactive_admin_a,
            admin_b_member_a=admin_b_member_a,
        )
    finally:
        clear_workspace_context()
